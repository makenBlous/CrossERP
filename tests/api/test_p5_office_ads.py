"""P5-02b 行政与广告投放（21 接口）全流程、权限、审批、撤销与确定性口径测试。"""

# ruff: noqa: RUF002, RUF003

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml  # type: ignore[import-untyped]
from fastapi.testclient import TestClient
from openpyxl import Workbook  # type: ignore[import-untyped]
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.ads import (
    get_ads_allocations_route,
    get_ads_campaigns_route,
    get_ads_imports_route,
    get_ads_performance_route,
    post_ads_imports_route,
    put_ads_campaign_allocation_route,
)
from crosserp.api.routers.office import (
    get_office_announcements_route,
    get_office_asset_by_id_route,
    get_office_assets_route,
    get_office_contracts_route,
    get_office_supplies_route,
    patch_office_contract_by_id_route,
    post_office_announcement_publish_route,
    post_office_announcements_route,
    post_office_asset_checkout_route,
    post_office_asset_dispose_route,
    post_office_asset_return_route,
    post_office_assets_depreciation_runs_route,
    post_office_assets_route,
    post_office_contracts_route,
    post_office_supply_requests_route,
)
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AccountingPeriod,
    AdCampaign,
    AdSpendDaily,
    AgentUndo,
    AuditLog,
    EntityVersion,
    HrEmployee,
    IamPermissionOverride,
    ImportBatch,
    OfficeAnnouncement,
    OfficeAsset,
    OfficeContract,
    OfficeDepreciationRun,
    OfficeSupply,
    OfficeSupplyRequest,
    RawRow,
    Store,
    UserRole,
    UserStoreGrant,
    Voucher,
    VoucherLine,
    WorkflowRule,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

_ALL_P5_OFFICE_ADS_PERMS = (
    "contract:read",
    "contract:create",
    "contract:write",
    "asset:read",
    "asset:create",
    "asset:write",
    "asset:submit",
    "journal_entry:create",
    "notification:read",
    "notification:write",
    "office_supply:read",
    "office_supply:create",
    "advertisement:read",
    "advertisement:write",
    "advertisement:import",
    "agent_suggestion:read",
    "agent_suggestion:create",
    "approval:read",
    "approval:approve",
)


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
    store_ids: tuple[UUID, ...] = (),
) -> Principal:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="P5-office-ads-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="p5 office ads test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        for store_id in store_ids:
            session.add(
                UserStoreGrant(
                    user_id=user.id,
                    store_id=store_id,
                    granted_by=user.id,
                    granted_at=now,
                )
            )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str) -> str:
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": "P5-office-ads-password-123"},
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_env(engine: Any) -> dict[str, Any]:
    now = datetime(2026, 11, 10, 8, 0, tzinfo=UTC)
    store_a = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="US",
        name="广告北美店A",
        currency="USD",
    )
    store_b = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="DE",
        name="广告德国店B",
        currency="EUR",
    )
    emp = HrEmployee(
        id=uuid4(),
        employee_no=f"EMP-{uuid4().hex[:6]}",
        user_id=None,
        name="张三",
        department_code="ops",
        position="运营专员",
        email="emp@example.invalid",
        employment_status="active",
        hire_date=date(2025, 1, 1),
        base_salary_amount=Decimal("10000.0000"),
        currency="CNY",
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    supply = OfficeSupply(
        id=uuid4(),
        code=f"SUP-{uuid4().hex[:6]}",
        name="A4打印纸",
        unit="box",
        on_hand_qty=10,
        safety_qty=2,
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add_all([store_a, store_b, emp, supply])
        session.add(
            AccountingPeriod(
                id=uuid4(),
                period="2026-11",
                status="open",
                closed_by=None,
                closed_at=None,
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return {
        "store_a": store_a.id,
        "store_b": store_b.id,
        "employee_id": emp.id,
        "supply_id": supply.id,
    }


def _make_xlsx_bytes(headers: list[str], rows: list[list[Any]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.append(headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def test_p5_office_ads_openapi_contract_21_endpoints(api_database: str) -> None:
    """21 个行政与广告接口全部与 docs/design/08/openapi-draft.yaml 的 x-crosserp 一致。"""
    spec_path = (
        Path(__file__).resolve().parents[2] / "docs" / "design" / "08" / "openapi-draft.yaml"
    )
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    draft_paths = spec["paths"]

    expected: list[tuple[str, str, Callable[..., Any]]] = [
        ("GET", "/api/v1/office/contracts", get_office_contracts_route),
        ("POST", "/api/v1/office/contracts", post_office_contracts_route),
        ("PATCH", "/api/v1/office/contracts/{id}", patch_office_contract_by_id_route),
        ("GET", "/api/v1/office/assets", get_office_assets_route),
        ("POST", "/api/v1/office/assets", post_office_assets_route),
        ("GET", "/api/v1/office/assets/{id}", get_office_asset_by_id_route),
        ("POST", "/api/v1/office/assets/{id}/checkout", post_office_asset_checkout_route),
        ("POST", "/api/v1/office/assets/{id}/return", post_office_asset_return_route),
        ("POST", "/api/v1/office/assets/{id}/dispose", post_office_asset_dispose_route),
        (
            "POST",
            "/api/v1/office/assets/depreciation-runs",
            post_office_assets_depreciation_runs_route,
        ),
        ("GET", "/api/v1/office/announcements", get_office_announcements_route),
        ("POST", "/api/v1/office/announcements", post_office_announcements_route),
        (
            "POST",
            "/api/v1/office/announcements/{id}/publish",
            post_office_announcement_publish_route,
        ),
        ("GET", "/api/v1/office/supplies", get_office_supplies_route),
        ("POST", "/api/v1/office/supply-requests", post_office_supply_requests_route),
        ("GET", "/api/v1/ads/campaigns", get_ads_campaigns_route),
        ("GET", "/api/v1/ads/imports", get_ads_imports_route),
        ("POST", "/api/v1/ads/imports", post_ads_imports_route),
        ("GET", "/api/v1/ads/performance", get_ads_performance_route),
        ("GET", "/api/v1/ads/allocations", get_ads_allocations_route),
        ("PUT", "/api/v1/ads/campaigns/{id}/allocation", put_ads_campaign_allocation_route),
    ]
    assert len(expected) == 21

    app = create_app(api_database)
    try:
        generated_paths = app.openapi()["paths"]
        for method, path, endpoint in expected:
            meta = ENDPOINT_METADATA[endpoint]
            draft_op = draft_paths[path][method.lower()]
            draft_x = draft_op["x-crosserp"]
            assert meta.permission == draft_x["permission"], f"{method} {path} permission"
            assert meta.risk_tier == draft_x["riskTier"], f"{method} {path} riskTier"
            assert meta.entity == draft_x["entity"], f"{method} {path} entity"
            assert meta.action == draft_x["action"], f"{method} {path} action"
            gen_x = generated_paths[path][method.lower()]["x-crosserp"]
            assert gen_x == meta.as_openapi()
    finally:
        app.state.database_engine.dispose()


def test_p5_office_ads_auth_csrf_permissions_and_idempotency(api_database: str) -> None:
    """验证 401 未登录、403 无权限/CSRF、以及 Idempotency-Key 幂等与身份隔离。"""
    app = create_app(api_database)
    engine = app.state.database_engine
    try:
        seeded = _seed_env(engine)
        _make_user(engine, "no_perm_user", roles=(), permissions=())
        _make_user(
            engine,
            "office_writer",
            roles=("owner_manager",),
            permissions=_ALL_P5_OFFICE_ADS_PERMS,
            store_ids=(seeded["store_a"],),
        )
        _make_user(
            engine,
            "office_writer_2",
            roles=("owner_manager",),
            permissions=_ALL_P5_OFFICE_ADS_PERMS,
            store_ids=(seeded["store_a"],),
        )

        with TestClient(app) as client:
            # 1. 未登录 401
            assert client.get("/api/v1/office/contracts").status_code == 401
            assert client.get("/api/v1/ads/campaigns").status_code == 401

            # 2. 无权限 404 FORBIDDEN (防枚举)
            csrf_np = _login(client, "no_perm_user")
            res_c = client.get("/api/v1/office/contracts")
            assert res_c.status_code == 404
            assert res_c.json()["code"] == "FORBIDDEN"
            res_p = client.get("/api/v1/ads/performance")
            assert res_p.status_code == 404
            assert res_p.json()["code"] == "FORBIDDEN"
            res_post = client.post(
                "/api/v1/office/contracts",
                headers={"X-CSRF-Token": csrf_np},
                json={"title": "t", "counterparty": "c", "expiresAt": "2027-01-01"},
            )
            assert res_post.status_code == 404
            assert res_post.json()["code"] == "FORBIDDEN"

            # 3. 缺 CSRF 403
            csrf_w1 = _login(client, "office_writer")
            bad_csrf = client.post(
                "/api/v1/office/contracts",
                json={
                    "title": "办公室租赁合同",
                    "counterparty": "园区物业",
                    "expiresAt": "2027-12-31",
                },
            )
            assert bad_csrf.status_code == 403

            # 4. Idempotency-Key 同人重放 & 跨人隔离
            idem_key = f"idem-contract-{uuid4().hex}"
            payload = {
                "title": "园区租赁合同",
                "counterparty": "园区物业",
                "expiresAt": "2027-12-31",
                "contractAmount": {"amountMinor": 120000000, "currency": "CNY"},
            }
            first = client.post(
                "/api/v1/office/contracts",
                headers={"X-CSRF-Token": csrf_w1, "Idempotency-Key": idem_key},
                json=payload,
            )
            assert first.status_code == 201, first.text
            replay = client.post(
                "/api/v1/office/contracts",
                headers={"X-CSRF-Token": csrf_w1, "Idempotency-Key": idem_key},
                json=payload,
            )
            assert replay.status_code == 201
            assert replay.json()["id"] == first.json()["id"]

            # 另一个人用同一 Idempotency-Key 不能命中别人的幂等结果，必须新建不同 id
            csrf_w2 = _login(client, "office_writer_2")
            other = client.post(
                "/api/v1/office/contracts",
                headers={"X-CSRF-Token": csrf_w2, "Idempotency-Key": idem_key},
                json=payload,
            )
            assert other.status_code == 201
            assert other.json()["id"] != first.json()["id"]
    finally:
        app.state.database_engine.dispose()


def test_p5_office_contracts_announcements_and_supplies_undo(api_database: str) -> None:
    """行政合同/公告/办公用品全流程：状态机、库存禁负、critical 仅真人、7个中风险撤销中4项验证。"""
    app = create_app(api_database)
    engine = app.state.database_engine
    try:
        seeded = _seed_env(engine)
        human = _make_user(
            engine,
            "office_admin_human",
            roles=("owner_manager",),
            permissions=_ALL_P5_OFFICE_ADS_PERMS,
        )
        agent = Principal(
            user_id=human.user_id,
            roles=human.roles,
            actor_type=ActorType.AGENT,
            agent_id="office-agent",
            on_behalf_of=human.user_id,
            channel="mcp",
        )

        with TestClient(app) as client:
            app.dependency_overrides[get_principal] = lambda: human

            # 1. 新建合同草稿 -> 24h cancel_draft 撤销删除
            c_del = client.post(
                "/api/v1/office/contracts",
                json={
                    "contractNo": "CT-TMP",
                    "title": "待撤销合同",
                    "counterparty": "临时供应商",
                    "expiresAt": "2027-06-30",
                },
            )
            assert c_del.status_code == 201, c_del.text
            c_del_id = c_del.json()["id"]
            undo_c_del = client.post(f"/api/v1/agent/suggestions/{c_del.json()['undoId']}/undo")
            assert undo_c_del.status_code == 200, undo_c_del.text
            assert undo_c_del.json()["undone"] is True
            with Session(engine) as session:
                assert session.get(OfficeContract, UUID(c_del_id)) is None

            # 2. 新建合同 -> PATCH 更新 -> 24h revert_update 撤销还原
            c_keep = client.post(
                "/api/v1/office/contracts",
                json={
                    "contractNo": "CT-001",
                    "title": "办公保洁合同",
                    "counterparty": "洁净公司",
                    "effectiveFrom": "2026-11-01",
                    "expiresAt": "2027-11-01",
                    "contractAmount": {"amountMinor": 50000000, "currency": "CNY"},
                    "note": "初始备注",
                },
            )
            assert c_keep.status_code == 201, c_keep.text
            c_id = c_keep.json()["id"]

            upd = client.patch(
                f"/api/v1/office/contracts/{c_id}",
                json={
                    "title": "办公保洁合同(修订)",
                    "status": "active",
                    "note": "已激活",
                    "expectedVersion": 1,
                },
            )
            assert upd.status_code == 200, upd.text
            assert upd.json()["status"] == "active"
            assert upd.json()["title"] == "办公保洁合同(修订)"

            listed_contracts = client.get("/api/v1/office/contracts?q=修订")
            assert listed_contracts.status_code == 200
            assert listed_contracts.json()["total"] == 1

            undo_upd = client.post(f"/api/v1/agent/suggestions/{upd.json()['undoId']}/undo")
            assert undo_upd.status_code == 200, undo_upd.text
            with Session(engine) as session:
                restored_c = session.get(OfficeContract, UUID(c_id))
                assert restored_c is not None
                assert restored_c.status == "draft"
                assert restored_c.title == "办公保洁合同"
                assert restored_c.note == "初始备注"

            # 3. 公告新建 (medium 24h cancel_draft) + critical publish 仅真人
            a_del = client.post(
                "/api/v1/office/announcements",
                json={"title": "误发公告", "content": "测试内容"},
            )
            assert a_del.status_code == 201
            a_del_id = a_del.json()["id"]
            assert (
                client.post(f"/api/v1/agent/suggestions/{a_del.json()['undoId']}/undo").status_code
                == 200
            )
            with Session(engine) as session:
                assert session.get(OfficeAnnouncement, UUID(a_del_id)) is None

            a_pub = client.post(
                "/api/v1/office/announcements",
                json={"title": "元旦放假通知", "content": "放假三天", "audience": "all"},
            )
            assert a_pub.status_code == 201
            a_pub_id = a_pub.json()["id"]

            # Agent 调用 critical 发布被拒绝 403 AI_AUTONOMY_CAPPED
            app.dependency_overrides[get_principal] = lambda: agent
            agent_pub = client.post(f"/api/v1/office/announcements/{a_pub_id}/publish", json={})
            assert agent_pub.status_code == 403
            assert agent_pub.json()["code"] == "AI_AUTONOMY_CAPPED"

            # 真人发布成功，重复发布 409
            app.dependency_overrides[get_principal] = lambda: human
            human_pub = client.post(f"/api/v1/office/announcements/{a_pub_id}/publish", json={})
            assert human_pub.status_code == 200, human_pub.text
            assert human_pub.json()["status"] == "published"
            assert (
                client.post(f"/api/v1/office/announcements/{a_pub_id}/publish", json={}).status_code
                == 409
            )
            ann_list = client.get("/api/v1/office/announcements?q=元旦")
            assert ann_list.status_code == 200
            assert ann_list.json()["total"] == 1

            # 4. 办公用品列表 + 领用扣减库存 + 防负库存 + 撤销归还库存
            sup_list = client.get("/api/v1/office/supplies?q=A4")
            assert sup_list.status_code == 200
            assert sup_list.json()["items"][0]["onHandQty"] == 10

            over_req = client.post(
                "/api/v1/office/supply-requests",
                json={"supplyId": str(seeded["supply_id"]), "requestedQty": 11, "reason": "超领"},
            )
            assert over_req.status_code in {409, 422}
            with Session(engine) as session:
                sup_row = session.get(OfficeSupply, seeded["supply_id"])
                assert sup_row is not None
                assert sup_row.on_hand_qty == 10

            ok_req = client.post(
                "/api/v1/office/supply-requests",
                json={
                    "supplyId": str(seeded["supply_id"]),
                    "requestedQty": 4,
                    "reason": "部门领用",
                },
            )
            assert ok_req.status_code == 201, ok_req.text
            assert ok_req.json()["remainingOnHandQty"] == 6
            req_id = ok_req.json()["id"]

            undo_sup = client.post(f"/api/v1/agent/suggestions/{ok_req.json()['undoId']}/undo")
            assert undo_sup.status_code == 200, undo_sup.text
            with Session(engine) as session:
                sup_row = session.get(OfficeSupply, seeded["supply_id"])
                assert sup_row is not None
                assert sup_row.on_hand_qty == 10
                assert session.get(OfficeSupplyRequest, UUID(req_id)) is None
    finally:
        app.state.database_engine.dispose()


def test_p5_office_assets_lifecycle_l2_approval_depreciation_and_dispose(
    api_database: str,
) -> None:
    """固定资产全周期: L2 创建审批生效、领用/归还+24h撤销、折旧与处置出平衡凭证."""
    app = create_app(api_database)
    engine = app.state.database_engine
    try:
        seeded = _seed_env(engine)
        submitter = _make_user(
            engine,
            "asset_submitter",
            roles=("hr_admin",),
            permissions=_ALL_P5_OFFICE_ADS_PERMS,
        )
        approver = _make_user(
            engine,
            "asset_approver",
            roles=("finance",),
            permissions=_ALL_P5_OFFICE_ADS_PERMS,
        )
        now = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
        with Session(engine) as session, session.begin():
            for approval_type in ("asset", "depreciationrun"):
                session.add(
                    WorkflowRule(
                        id=uuid4(),
                        approval_type=approval_type,
                        version=1,
                        steps_json=[{"kind": "role", "role": "finance"}],
                        enabled=True,
                        updated_by=approver.user_id,
                        updated_at=now,
                    )
                )

        with TestClient(app) as client:
            app.dependency_overrides[get_principal] = lambda: submitter

            # 1. Asset.create (high L2): 原值 10,000, 残值 1,000, 36月 -> 月折旧 250.0000
            create_res = client.post(
                "/api/v1/office/assets",
                json={
                    "assetCode": "FA-2026-001",
                    "name": "高性能工作站",
                    "category": "it_equipment",
                    "purchaseAmount": {"amountMinor": 100000000, "currency": "CNY"},
                    "salvageAmount": {"amountMinor": 10000000, "currency": "CNY"},
                    "usefulLifeMonths": 36,
                },
            )
            assert create_res.status_code == 201, create_res.text
            assert create_res.json()["applied"] is False
            asset_approval_id = create_res.json()["approvalId"]

            # 审批前资产未入库
            with Session(engine) as session:
                assert session.scalar(select(func.count(OfficeAsset.id))) == 0

            # 财务经理批准 -> register_effect("Asset.create") 生效建卡
            app.dependency_overrides[get_principal] = lambda: approver
            dec_asset = client.post(
                f"/api/v1/approvals/{asset_approval_id}/decide",
                json={"decision": "approve", "comment": "同意购置建卡"},
            )
            assert dec_asset.status_code == 200, dec_asset.text
            assert dec_asset.json()["status"] == "approved"

            app.dependency_overrides[get_principal] = lambda: submitter
            assets_list = client.get("/api/v1/office/assets?q=FA-2026-001")
            assert assets_list.status_code == 200
            assert assets_list.json()["total"] == 1
            asset_id = assets_list.json()["items"][0]["id"]
            assert assets_list.json()["items"][0]["status"] == "idle"
            assert assets_list.json()["items"][0]["monthlyDepreciationAmount"] == {
                "amountMinor": 2500000,
                "currency": "CNY",
            }

            detail_res = client.get(f"/api/v1/office/assets/{asset_id}")
            assert detail_res.status_code == 200
            assert detail_res.json()["netBookValue"] == {
                "amountMinor": 100000000,
                "currency": "CNY",
            }

            # 2. 领用 -> 撤销 -> 再领用 -> 归还(防重复归还) -> 撤销归还 -> 再归还
            co1 = client.post(
                f"/api/v1/office/assets/{asset_id}/checkout",
                json={"holderEmployeeId": str(seeded["employee_id"]), "note": "领用测试"},
            )
            assert co1.status_code == 200, co1.text
            assert co1.json()["status"] == "assigned"

            undo_co = client.post(f"/api/v1/agent/suggestions/{co1.json()['undoId']}/undo")
            assert undo_co.status_code == 200, undo_co.text
            assert client.get(f"/api/v1/office/assets/{asset_id}").json()["status"] == "idle"

            co2 = client.post(
                f"/api/v1/office/assets/{asset_id}/checkout",
                json={"holderEmployeeId": str(seeded["employee_id"])},
            )
            assert co2.status_code == 200
            assert co2.json()["status"] == "assigned"

            # 已领用状态不允许处置 (409)
            bad_disp = client.post(
                f"/api/v1/office/assets/{asset_id}/dispose",
                json={"period": "2026-11", "reason": "未归还先处置"},
            )
            assert bad_disp.status_code == 409

            ret1 = client.post(f"/api/v1/office/assets/{asset_id}/return", json={"note": "归还"})
            assert ret1.status_code == 200, ret1.text
            assert ret1.json()["status"] == "idle"

            # 防重复归还 409
            dup_ret = client.post(f"/api/v1/office/assets/{asset_id}/return", json={})
            assert dup_ret.status_code == 409

            # 撤销归还 revert_return -> 回到 assigned -> 再次归还回到 idle
            undo_ret = client.post(f"/api/v1/agent/suggestions/{ret1.json()['undoId']}/undo")
            assert undo_ret.status_code == 200, undo_ret.text
            detail_after_undo_ret = client.get(f"/api/v1/office/assets/{asset_id}").json()
            assert detail_after_undo_ret["status"] == "assigned"
            assert detail_after_undo_ret["holderEmployeeId"] == str(seeded["employee_id"])

            ret2 = client.post(f"/api/v1/office/assets/{asset_id}/return", json={})
            assert ret2.status_code == 200
            assert ret2.json()["status"] == "idle"

            # 3. 计提月度折旧 DepreciationRun.create (high L2) -> 审批通过生成平衡折旧凭证草稿
            dep_req = client.post(
                "/api/v1/office/assets/depreciation-runs",
                json={"period": "2026-11", "currency": "CNY"},
            )
            assert dep_req.status_code == 201 or dep_req.status_code == 200, dep_req.text
            assert dep_req.json()["applied"] is False
            dep_approval_id = dep_req.json()["approvalId"]

            app.dependency_overrides[get_principal] = lambda: approver
            dep_dec = client.post(
                f"/api/v1/approvals/{dep_approval_id}/decide",
                json={"decision": "approve", "comment": "核准计提折旧"},
            )
            assert dep_dec.status_code == 200, dep_dec.text

            with Session(engine) as session:
                runs = list(session.scalars(select(OfficeDepreciationRun)))
                assert len(runs) == 1
                run = runs[0]
                assert run.period == "2026-11"
                assert run.asset_count == 1
                assert to_amount_minor(run.depreciation_amount) == 2500000
                assert run.voucher_id is not None
                v_dep = session.get(Voucher, run.voucher_id)
                assert v_dep is not None
                assert v_dep.state == "draft"
                assert v_dep.total_debit == v_dep.total_credit == Decimal("250.0000")
                dep_lines = list(
                    session.scalars(select(VoucherLine).where(VoucherLine.voucher_id == v_dep.id))
                )
                assert len(dep_lines) == 2
                asset_row = session.get(OfficeAsset, UUID(asset_id))
                assert asset_row is not None
                assert asset_row.accumulated_depreciation_amount == Decimal("250.0000")

            # 同期间重复计提折旧拒绝 409
            app.dependency_overrides[get_principal] = lambda: submitter
            dup_dep = client.post(
                "/api/v1/office/assets/depreciation-runs",
                json={"period": "2026-11", "currency": "CNY"},
            )
            assert dup_dep.status_code == 409

            # 4. 资产处置 Asset.dispose (high L2) -> 审批通过置 disposed 并生成平衡处置凭证草稿
            disp_req = client.post(
                f"/api/v1/office/assets/{asset_id}/dispose",
                json={
                    "period": "2026-11",
                    "disposalAmount": {"amountMinor": 30000000, "currency": "CNY"},
                    "reason": "设备置换处置",
                },
            )
            assert disp_req.status_code == 200, disp_req.text
            assert disp_req.json()["applied"] is False
            disp_approval_id = disp_req.json()["approvalId"]

            app.dependency_overrides[get_principal] = lambda: approver
            disp_dec = client.post(
                f"/api/v1/approvals/{disp_approval_id}/decide",
                json={"decision": "approve", "comment": "核准资产处置"},
            )
            assert disp_dec.status_code == 200, disp_dec.text

            with Session(engine) as session:
                disposed_asset = session.get(OfficeAsset, UUID(asset_id))
                assert disposed_asset is not None
                assert disposed_asset.status == "disposed"
                assert disposed_asset.dispose_voucher_id is not None
                v_disp = session.get(Voucher, disposed_asset.dispose_voucher_id)
                assert v_disp is not None
                assert v_disp.state == "draft"
                assert v_disp.source_type == "asset_dispose"
                assert v_disp.total_debit == v_disp.total_credit == Decimal("13000.0000")
    finally:
        app.state.database_engine.dispose()


def test_p5_ads_import_dedup_undo_decimal_performance_and_allocation_l2(
    api_database: str,
) -> None:
    """广告 6 接口全流程：店铺隔离、CSV/XLSX 导入哈希幂等、24h撤销、纯Decimal指标与L2分摊。"""
    app = create_app(api_database)
    engine = app.state.database_engine
    try:
        seeded = _seed_env(engine)
        store_a: UUID = seeded["store_a"]
        store_b: UUID = seeded["store_b"]

        ad_ops = _make_user(
            engine,
            "ad_ops_store_a",
            roles=("advertising",),
            permissions=_ALL_P5_OFFICE_ADS_PERMS,
            store_ids=(store_a,),
        )
        ad_approver = _make_user(
            engine,
            "ad_approver",
            roles=("finance",),
            permissions=_ALL_P5_OFFICE_ADS_PERMS,
            store_ids=(store_a, store_b),
        )
        now = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="adcampaign",
                    version=1,
                    steps_json=[{"kind": "role", "role": "finance"}],
                    enabled=True,
                    updated_by=ad_approver.user_id,
                    updated_at=now,
                )
            )

        csv_bytes = (
            "store_id,campaign_code,campaign_name,platform,spend_date,currency,"
            "spend_amount,sales_revenue_amount,impressions,clicks\n"
            f"{store_a},CAMP-US-01,北美SP核心词,amazon,2026-11-10,USD,33.33,99.99,1000,50\n"
            f"{store_a},CAMP-US-02,北美SB品牌词,amazon,2026-11-11,USD,10.00,0,500,10\n"
        ).encode()

        cross_store_csv = (
            "store_id,campaign_code,campaign_name,platform,spend_date,currency,"
            "spend_amount,sales_revenue_amount,impressions,clicks\n"
            f"{store_b},CAMP-DE-01,德国越权活动,amazon,2026-11-10,EUR,20.00,80.00,400,20\n"
        ).encode()

        xlsx_bytes = _make_xlsx_bytes(
            [
                "campaign_code",
                "campaign_name",
                "spend_date",
                "currency",
                "spend_amount",
                "sales_revenue_amount",
                "impressions",
                "clicks",
            ],
            [
                ["CAMP-US-01", "北美SP核心词", "2026-11-12", "USD", "16.67", "50.01", 500, 25],
            ],
        )

        with TestClient(app) as client:
            app.dependency_overrides[get_principal] = lambda: ad_ops

            # 1. 跨店铺广告导入被拒绝 403 DATA_SCOPE_DENIED
            cross_imp = client.post(
                "/api/v1/ads/imports",
                files={"file": ("de_ads.csv", cross_store_csv, "text/csv")},
            )
            assert cross_imp.status_code == 403
            assert cross_imp.json()["code"] == "DATA_SCOPE_DENIED"

            # 2. CSV 广告花费导入成功
            imp1 = client.post(
                "/api/v1/ads/imports",
                files={"file": ("us_ads.csv", csv_bytes, "text/csv")},
                data={"meta": f'{{"storeId": "{store_a}", "platform": "amazon"}}'},
            )
            assert imp1.status_code == 201, imp1.text
            imp1_body = imp1.json()
            assert imp1_body["deduplicated"] is False
            assert imp1_body["rowCount"] == 2
            batch1_id = imp1_body["id"]

            # 3. 相同文件哈希重复导入 -> 幂等返回原批次（不重复写 RawRow/AdSpendDaily/不重复累加）
            imp1_dup = client.post(
                "/api/v1/ads/imports",
                files={"file": ("us_ads_copy.csv", csv_bytes, "text/csv")},
            )
            assert imp1_dup.status_code == 201, imp1_dup.text
            assert imp1_dup.json()["deduplicated"] is True
            assert imp1_dup.json()["id"] == batch1_id

            with Session(engine) as session:
                assert (
                    session.scalar(
                        select(func.count(RawRow.id)).where(RawRow.batch_id == UUID(batch1_id))
                    )
                    == 2
                )
                assert (
                    session.scalar(
                        select(func.count(AdSpendDaily.id)).where(
                            AdSpendDaily.import_batch_id == UUID(batch1_id)
                        )
                    )
                    == 2
                )

            # 4. 查询活动、导入批次与纯 Decimal 效果指标
            camps_res = client.get("/api/v1/ads/campaigns")
            assert camps_res.status_code == 200
            assert camps_res.json()["total"] == 2
            # 过滤其他店铺返回 403
            assert client.get(f"/api/v1/ads/campaigns?storeId={store_b}").status_code == 403

            imps_res = client.get("/api/v1/ads/imports")
            assert imps_res.status_code == 200
            assert imps_res.json()["total"] == 1

            perf_res = client.get("/api/v1/ads/performance?sort=-spend")
            assert perf_res.status_code == 200
            perf_items = perf_res.json()["items"]
            assert len(perf_items) == 2
            # CAMP-US-01: spend=33.33, sales=99.99 -> ACoS=0.3333, ROAS=3.0000, CTR=0.0500
            p0 = perf_items[0]
            assert p0["campaignCode"] == "CAMP-US-01"
            assert p0["spend"] == {"amountMinor": 333300, "currency": "USD"}
            assert p0["salesRevenue"] == {"amountMinor": 999900, "currency": "USD"}
            assert p0["acos"] == "0.3333"
            assert p0["roas"] == "3.0000"
            assert p0["ctr"] == "0.0500"
            # CAMP-US-02: sales=0 -> acos=None, roas=0.0000
            p1 = perf_items[1]
            assert p1["campaignCode"] == "CAMP-US-02"
            assert p1["acos"] is None
            assert p1["roas"] == "0.0000"

            # 5. XLSX 导入并通过 24h 撤销 (IngestBatch.cancel_ad_import) 清理花费并置 superseded
            imp_xlsx = client.post(
                "/api/v1/ads/imports",
                files={
                    "file": (
                        "us_ads_extra.xlsx",
                        xlsx_bytes,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                data={"meta": f'{{"storeId": "{store_a}"}}'},
            )
            assert imp_xlsx.status_code == 201, imp_xlsx.text
            xlsx_batch_id = imp_xlsx.json()["id"]
            xlsx_undo_id = imp_xlsx.json()["undoId"]

            # 导入后 CAMP-US-01 累计花费为 33.33 + 16.67 = 50.00
            camp_us_01_id = p0["campaignId"]
            with Session(engine) as session:
                camp_row = session.get(AdCampaign, UUID(camp_us_01_id))
                assert camp_row is not None
                assert camp_row.spend_amount == Decimal("50.0000")

            undo_imp = client.post(f"/api/v1/agent/suggestions/{xlsx_undo_id}/undo")
            assert undo_imp.status_code == 200, undo_imp.text
            assert undo_imp.json()["undone"] is True

            with Session(engine) as session:
                batch_row = session.get(ImportBatch, UUID(xlsx_batch_id))
                assert batch_row is not None
                assert batch_row.status == "superseded"
                assert (
                    session.scalar(
                        select(func.count(AdSpendDaily.id)).where(
                            AdSpendDaily.import_batch_id == UUID(xlsx_batch_id)
                        )
                    )
                    == 0
                )
                camp_row = session.get(AdCampaign, UUID(camp_us_01_id))
                assert camp_row is not None
                assert camp_row.spend_amount == Decimal("33.3300")

            # 6. PUT /ads/campaigns/{id}/allocation (high L2): 禁 float、校验比例和=1、审批生效
            bad_float = client.put(
                f"/api/v1/ads/campaigns/{camp_us_01_id}/allocation",
                json={
                    "period": "2026-11",
                    "items": [{"internalSku": "SKU-1", "ratio": 0.5}],
                },
            )
            assert bad_float.status_code == 422

            bad_sum = client.put(
                f"/api/v1/ads/campaigns/{camp_us_01_id}/allocation",
                json={
                    "period": "2026-11",
                    "items": [
                        {"internalSku": "SKU-1", "ratio": "0.6000"},
                        {"internalSku": "SKU-2", "ratio": "0.3000"},
                    ],
                },
            )
            assert bad_sum.status_code == 422
            assert bad_sum.json()["details"]["rule"] == "AD_ALLOCATION_RATIO_SUM_NOT_ONE"

            # 在 store_b 建活动验证越权 403
            camp_b_id = uuid4()
            with Session(engine) as session, session.begin():
                session.add(
                    AdCampaign(
                        id=camp_b_id,
                        store_id=store_b,
                        campaign_code="CAMP-DE-99",
                        name="德国活动",
                        platform="amazon",
                        currency="EUR",
                        spend_amount=Decimal("20.0000"),
                        sales_revenue_amount=Decimal("60.0000"),
                        impressions=100,
                        clicks=5,
                        status="active",
                        version=1,
                        created_at=now,
                        updated_at=now,
                        provenance_json={},
                    )
                )
            assert (
                client.put(
                    f"/api/v1/ads/campaigns/{camp_b_id}/allocation",
                    json={
                        "period": "2026-11",
                        "items": [{"internalSku": "SKU-DE-1", "ratio": "1"}],
                    },
                ).status_code
                == 403
            )

            # 合法提交分摊比例 0.4 + 0.6 = 1 -> 走 L2 审批 -> 批准后写入 AdAllocation
            alloc_req = client.put(
                f"/api/v1/ads/campaigns/{camp_us_01_id}/allocation",
                json={
                    "period": "2026-11",
                    "items": [
                        {"internalSku": "SKU-US-1", "ratio": "0.4"},
                        {"internalSku": "SKU-US-2", "ratio": "0.6"},
                    ],
                },
            )
            assert alloc_req.status_code == 200, alloc_req.text
            assert alloc_req.json()["applied"] is False
            alloc_approval_id = alloc_req.json()["approvalId"]

            # 审批前尚未写入 AdAllocation
            assert client.get("/api/v1/ads/allocations").json()["total"] == 0

            app.dependency_overrides[get_principal] = lambda: ad_approver
            alloc_dec = client.post(
                f"/api/v1/approvals/{alloc_approval_id}/decide",
                json={"decision": "approve", "comment": "同意广告分摊比例"},
            )
            assert alloc_dec.status_code == 200, alloc_dec.text

            app.dependency_overrides[get_principal] = lambda: ad_ops
            alloc_list = client.get("/api/v1/ads/allocations?period=2026-11")
            assert alloc_list.status_code == 200
            assert alloc_list.json()["total"] == 2
            alloc_items = {it["internalSku"]: it for it in alloc_list.json()["items"]}
            # 33.33 * 0.4 = 13.3320 -> 133320 minor; 33.33 * 0.6 = 19.9980 -> 199980 minor
            assert alloc_items["SKU-US-1"]["allocatedSpend"] == {
                "amountMinor": 133320,
                "currency": "USD",
            }
            assert alloc_items["SKU-US-2"]["allocatedSpend"] == {
                "amountMinor": 199980,
                "currency": "USD",
            }

            with Session(engine) as session:
                assert (
                    int(
                        session.scalar(
                            select(func.count(AuditLog.id)).where(
                                AuditLog.action == "AdCampaign.set_allocation"
                            )
                        )
                        or 0
                    )
                    >= 1
                )
                assert (
                    int(
                        session.scalar(
                            select(func.count(EntityVersion.id)).where(
                                EntityVersion.action_id == "AdCampaign.set_allocation"
                            )
                        )
                        or 0
                    )
                    >= 1
                )
                assert (
                    int(
                        session.scalar(
                            select(func.count(AgentUndo.id)).where(AgentUndo.undone_at.is_not(None))
                        )
                        or 0
                    )
                    >= 1
                )
    finally:
        app.state.database_engine.dispose()


def test_p5_ads_allocation_optimistic_lock_after_import(api_database: str) -> None:
    """导入创建的广告活动提交分摊比例时，校验 EntityVersion 与 AdCampaign.version 乐观锁一致。"""
    app = create_app(api_database)
    engine = app.state.database_engine
    try:
        seeded = _seed_env(engine)
        store_a: UUID = seeded["store_a"]

        ad_ops = _make_user(
            engine,
            "ad_ops_lock",
            roles=("advertising",),
            permissions=_ALL_P5_OFFICE_ADS_PERMS,
            store_ids=(store_a,),
        )
        ad_approver = _make_user(
            engine,
            "ad_approver_lock",
            roles=("finance",),
            permissions=_ALL_P5_OFFICE_ADS_PERMS,
            store_ids=(store_a,),
        )
        now = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="adcampaign",
                    version=1,
                    steps_json=[{"kind": "role", "role": "finance"}],
                    enabled=True,
                    updated_by=ad_approver.user_id,
                    updated_at=now,
                )
            )

        csv_bytes = (
            "store_id,campaign_code,campaign_name,platform,spend_date,currency,"
            "spend_amount,sales_revenue_amount,impressions,clicks\n"
            f"{store_a},CAMP-LOCK-01,乐观锁验证活动,amazon,2026-11-12,USD,50.00,150.00,800,40\n"
        ).encode()

        app.dependency_overrides[get_principal] = lambda: ad_ops
        with TestClient(app) as client:
            imp_res = client.post(
                "/api/v1/ads/imports",
                files={"file": ("lock_ads.csv", csv_bytes, "text/csv")},
                data={"meta": f'{{"storeId": "{store_a}", "platform": "amazon"}}'},
            )
            assert imp_res.status_code == 201, imp_res.text

            camps = client.get("/api/v1/ads/campaigns")
            assert camps.status_code == 200, camps.text
            camp_item = next(
                item for item in camps.json()["items"] if item["campaignCode"] == "CAMP-LOCK-01"
            )
            camp_id = camp_item["id"]
            current_version = int(camp_item["version"])
            assert current_version == 2

            stale_res = client.put(
                f"/api/v1/ads/campaigns/{camp_id}/allocation",
                json={
                    "period": "2026-11",
                    "expectedVersion": current_version - 1,
                    "items": [{"internalSku": "SKU-US-1", "ratio": "1"}],
                },
            )
            assert stale_res.status_code == 409, stale_res.text
            assert stale_res.json()["code"] == "CONFLICT_VERSION"

            ok_res = client.put(
                f"/api/v1/ads/campaigns/{camp_id}/allocation",
                json={
                    "period": "2026-11",
                    "expectedVersion": current_version,
                    "items": [
                        {"internalSku": "SKU-US-1", "ratio": "0.6000"},
                        {"internalSku": "SKU-US-2", "ratio": "0.4000"},
                    ],
                },
            )
            assert ok_res.status_code == 200, ok_res.text
            assert ok_res.json()["applied"] is False
            approval_id = ok_res.json()["approvalId"]

            app.dependency_overrides[get_principal] = lambda: ad_approver
            dec_res = client.post(
                f"/api/v1/approvals/{approval_id}/decide",
                json={"decision": "approve", "comment": "确认版本同步并批准"},
            )
            assert dec_res.status_code == 200, dec_res.text

            app.dependency_overrides[get_principal] = lambda: ad_ops
            camps_after = client.get("/api/v1/ads/campaigns")
            assert camps_after.status_code == 200
            updated_item = next(
                item
                for item in camps_after.json()["items"]
                if item["campaignCode"] == "CAMP-LOCK-01"
            )
            assert int(updated_item["version"]) == current_version + 1
    finally:
        app.state.database_engine.dispose()
