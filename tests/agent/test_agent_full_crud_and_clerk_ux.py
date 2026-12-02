"""文员零门槛体验、动作别名归一化、智能双模删商品与全域模糊 CRUD 测试。"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.agent.erp_queries import (
    execute_controlled_action,
    normalize_action_id,
    query_crm,
)
from crosserp.agent.worker_adapter import _EXECUTE_ACTION_PERMISSIONS
from crosserp.api.errors import APIError
from crosserp.audit.log import verify_chain
from crosserp.auth.roles import Role
from crosserp.auth.sessions import create_session
from crosserp.db.migrate import upgrade_head
from crosserp.db.repo.users import create_user, get_by_username
from crosserp.db.schema import (
    Approval,
    Brand,
    Category,
    CrmCustomer,
    InventoryAlert,
    OrderException,
    ProfitSnapshot,
    PurchaseOrder,
    ReconRun,
    Sku,
    SkuCost,
    Store,
    Warehouse,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.demo.realistic_seed import force_reset_demo_dataset
from crosserp.iam.service import IAMService
from crosserp.ontology.catalog import load_catalog
from crosserp.platform.permissions import DefaultPermissionService, PermissionDenied
from crosserp.platform.principal import ActorType, Principal
from crosserp.web.app import create_app


def _make_admin_principal(session: Session) -> Principal:
    admin = get_by_username(session, "admin")
    assert admin is not None
    return Principal(
        user_id=admin.id,
        roles=frozenset(r.value for r in Role),
        session_id="clerk-ux-test-admin",
        actor_type=ActorType.AGENT,
        agent_id="copilot-agent",
        on_behalf_of=admin.id,
        channel="web",
    )


def _setup_seeded_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> str:
    monkeypatch.setenv("CROSSERP_SECRET_KEY", "test-master-key-clerk-friendly-2026")
    db_file = tmp_path / f"{name}.db"
    db_url = sqlite_file_url(db_file)
    upgrade_head(db_url)
    engine = make_engine(db_url)
    force_reset_demo_dataset(engine, db_url)
    engine.dispose()
    return db_url


def test_realistic_seed_five_stores_profit_recon_and_friendly_approvals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_url = _setup_seeded_db(tmp_path, monkeypatch, "seed_stores_recon")
    monkeypatch.setenv("CROSSERP_DATABASE_URL", db_url)
    monkeypatch.setenv("CROSSERP_FILES_DIR", str(tmp_path / "files"))
    engine = make_engine(db_url)

    with Session(engine) as session, session.begin():
        stores = list(session.scalars(select(Store)))
        assert len(stores) == 5
        assert session.scalar(select(func.count()).select_from(Sku)) == 60
        assert session.scalar(select(func.count()).select_from(Approval)) == 8
        assert verify_chain(session).ok is True

        profit_store_ids = set(session.scalars(select(ProfitSnapshot.store_id)))
        recon_store_ids = set(session.scalars(select(ReconRun.store_id)))
        for st in stores:
            assert st.id in profit_store_ids
            assert st.id in recon_store_ids

        admin_row = get_by_username(session, "admin")
        assert admin_row is not None
        sess_token = create_session(
            session, admin_row, ip="127.0.0.1", user_agent="pytest", hours=24
        )

    app = create_app()
    with TestClient(app) as client:
        client.cookies.set("crosserp_session", sess_token.value)
        resp = client.get("/api/v1/approvals")
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert len(items) == 8
        for item in items:
            assert item["title"] not in {"PurchaseOrder", "AgentSuggestion"}
            assert "审批" in item["title"] or "申请" in item["title"]
            assert type(item["resolution"]) is dict
            assert item["resolution"]["note"]

    engine.dispose()


def test_action_aliases_and_smart_sku_delete_dual_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_url = _setup_seeded_db(tmp_path, monkeypatch, "sku_delete_dual")
    engine = make_engine(db_url)
    catalog = load_catalog()

    assert normalize_action_id("删除商品") == "Sku.delete"
    assert normalize_action_id("sku.update") == "Sku.update"
    assert normalize_action_id("关闭异常订单") == "OrderException.resolve"
    assert normalize_action_id("取消采购单") == "PurchaseOrder.cancel"

    with Session(engine) as session, session.begin():
        perms = DefaultPermissionService(IAMService(engine))
        principal = _make_admin_principal(session)
        run_id = uuid.uuid4()

        # 1. 创建无业务往来的测试新品并彻底删除
        created, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={
                "action": "新增商品",
                "internalSku": "INT-TMP-DEL-01",
                "title": "临时测试防风打火机",
                "brandName": "UrbanTrail",
                "categoryName": "户外装备",
                "unitCost": "12.50",
            },
        )
        assert created["ok"] is True
        assert session.scalar(select(Sku).where(Sku.internal_sku == "INT-TMP-DEL-01")) is not None

        deleted_res, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={"action": "删除商品", "q": "临时测试防风打火机"},
        )
        assert deleted_res["ok"] is True
        assert deleted_res["deletedPermanently"] is True
        assert deleted_res["deactivated"] is False
        assert "Sku.delete" not in deleted_res["message"]
        assert "彻底删除" in deleted_res["message"]
        assert session.scalar(select(Sku).where(Sku.internal_sku == "INT-TMP-DEL-01")) is None
        assert (
            session.scalar(select(SkuCost).where(SkuCost.internal_sku == "INT-TMP-DEL-01")) is None
        )

        # 2. 对已有销售/库存/利润往来的老商品触发智能删除 -> 自动转为停用下架
        deact_res, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={"action": "sku.delete", "q": "INT-CUP-500"},
        )
        assert deact_res["ok"] is True
        assert deact_res["deletedPermanently"] is False
        assert deact_res["deactivated"] is True
        assert len(deact_res["reasons"]) >= 1
        assert "停用下架" in deact_res["message"]
        for forbidden_term in ("Sku.delete", "active=false", "UUID", "SHA"):
            assert forbidden_term not in deact_res["message"]
        cup_row = session.scalar(select(Sku).where(Sku.internal_sku == "INT-CUP-500"))
        assert cup_row is not None
        assert cup_row.active is False

    engine.dispose()


def test_fuzzy_crud_across_all_business_domains_and_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_url = _setup_seeded_db(tmp_path, monkeypatch, "fuzzy_full_crud")
    engine = make_engine(db_url)
    catalog = load_catalog()

    with Session(engine) as session, session.begin():
        perms = DefaultPermissionService(IAMService(engine))
        principal = _make_admin_principal(session)
        run_id = uuid.uuid4()

        # 1. Sku.update (模糊定位 + 改名 + 改成本)
        sku_upd, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={
                "action": "Sku.update",
                "q": "马克杯",
                "newTitle": "极简陶瓷保温马克杯 320ml",
                "unitCost": "21.80",
                "currency": "CNY",
            },
        )
        assert sku_upd["ok"] is True
        assert "极简陶瓷保温马克杯 320ml" in sku_upd["message"]

        # 2. Brand.create / Brand.update / Brand.delete
        execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={"action": "Brand.create", "name": "TempOutdoor"},
        )
        b_upd, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={"action": "Brand.update", "oldName": "TempOutdoor", "newName": "PeakWalk"},
        )
        assert b_upd["name"] == "PeakWalk"
        b_del, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={"action": "Brand.delete", "q": "PeakWalk"},
        )
        assert b_del["ok"] is True
        peak_row = session.scalar(select(Brand).where(Brand.name == "PeakWalk"))
        assert peak_row is not None
        assert peak_row.active is False

        # 3. Category.create / Category.update / Category.delete
        execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={"action": "Category.create", "name": "临时测试类目"},
        )
        c_upd, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={
                "action": "Category.update",
                "oldName": "临时测试类目",
                "newName": "便携出行",
            },
        )
        assert c_upd["name"] == "便携出行"
        c_del, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={"action": "Category.delete", "q": "便携出行"},
        )
        assert c_del["ok"] is True
        cat_row = session.scalar(select(Category).where(Category.name == "便携出行"))
        assert cat_row is not None
        assert cat_row.active is False

        # 4. Warehouse.update (改仓管员)
        wh_upd, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={"action": "Warehouse.update", "q": "深圳", "owner": "陈伟"},
        )
        assert wh_upd["ok"] is True
        sz_wh = session.scalar(select(Warehouse).where(Warehouse.name.ilike("%深圳%")))
        assert sz_wh is not None
        assert sz_wh.owner == "陈伟"

        # 5. InventoryAlert.ack
        ack_res, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={"action": "InventoryAlert.ack", "q": "INT-CUP-500", "comment": "已安排补货"},
        )
        assert ack_res["ok"] is True
        ack_row = session.get(InventoryAlert, uuid.UUID(ack_res["alertId"]))
        assert ack_row is not None
        assert ack_row.status == "acked"

        # 6. PurchaseOrder.create (多行) -> submit -> cancel (安全转为待审批建议单)
        po_create, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={
                "action": "PurchaseOrder.create",
                "supplierName": "星耀",
                "lines": [
                    {"internalSku": "INT-CUP-500", "qty": 60, "unitPrice": "25.50"},
                    {"internalSku": "INT-MUG-300", "qty": 40, "unitPrice": "21.00"},
                ],
            },
        )
        assert po_create["ok"] is True
        po_uuid = uuid.UUID(po_create["purchaseOrderId"])
        po_sub, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={"action": "PurchaseOrder.submit", "purchaseOrderId": str(po_uuid)},
        )
        assert po_sub["ok"] is True
        po_cancel, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={
                "action": "PurchaseOrder.cancel",
                "purchaseOrderId": str(po_uuid),
                "reason": "重复下单申请取消",
            },
        )
        assert po_cancel["ok"] is True
        assert po_cancel["mode"] == "suggestion_submitted_for_approval"
        po_after = session.get(PurchaseOrder, po_uuid)
        assert po_after is not None
        assert po_after.status != "cancelled"

        # 7. OrderException.resolve (按订单号模糊关闭)
        exc_res, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={
                "action": "OrderException.resolve",
                "orderNo": "9901",
                "comment": "已电话核对并更正门牌号",
            },
        )
        assert exc_res["ok"] is True
        exc_row = session.get(OrderException, uuid.UUID(exc_res["exceptionId"]))
        assert exc_row is not None
        assert exc_row.status == "resolved"

        # 8. CRM 查询与新建/更新/停用
        crm_data, _ = query_crm(session, q=None, limit=10)
        assert len(crm_data["customers"]) == 10
        cust_add, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={
                "action": "CrmCustomer.create",
                "name": "Nordic Outdoor GmbH",
                "country": "DE",
                "currency": "EUR",
                "note": "重点户外渠道客户",
            },
        )
        assert cust_add["ok"] is True
        cust_upd, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={
                "action": "CrmCustomer.update",
                "q": "Nordic Outdoor",
                "note": "已签年度经销协议",
            },
        )
        assert cust_upd["ok"] is True
        cust_del, _ = execute_controlled_action(
            session,
            catalog=catalog,
            principal=principal,
            permission_service=perms,
            run_id=run_id,
            arguments={"action": "CrmCustomer.delete", "q": "Nordic Outdoor"},
        )
        assert cust_del["ok"] is True
        cust_row = session.scalar(
            select(CrmCustomer).where(CrmCustomer.name == "Nordic Outdoor GmbH")
        )
        assert cust_row is not None
        assert cust_row.status == "inactive"

        # 9. 无权角色权限映射与拦截验证
        assert _EXECUTE_ACTION_PERMISSIONS["Sku.delete"] == "item:write"
        assert _EXECUTE_ACTION_PERMISSIONS["OrderException.resolve"] == "sales_order:write"
        viewer_user = create_user(
            session,
            username="clerk-viewer",
            password="Viewer-Pass-2026!",
            roles=(Role.VIEWER,),
        )
        viewer_principal = Principal(
            user_id=viewer_user.id,
            roles=frozenset({Role.VIEWER.value}),
            session_id="clerk-ux-viewer",
            actor_type=ActorType.AGENT,
            agent_id="copilot-agent",
            on_behalf_of=viewer_user.id,
            channel="web",
        )
        with pytest.raises((PermissionDenied, APIError)):
            execute_controlled_action(
                session,
                catalog=catalog,
                principal=viewer_principal,
                permission_service=perms,
                run_id=run_id,
                arguments={"action": "删除商品", "q": "INT-CUP-500"},
            )

    engine.dispose()
