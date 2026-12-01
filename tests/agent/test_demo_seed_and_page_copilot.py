"""强制全套真实模拟数据重启重置、富数据源引用与页面助理全能力单测。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.agent.crypto import DEFAULT_MODEL_CONFIG_AAD, SecretKeyRing
from crosserp.agent.erp_queries import (
    execute_controlled_action,
    execute_ui_command,
    query_orders,
    query_profit_list,
)
from crosserp.audit.log import verify_chain
from crosserp.auth.roles import Role
from crosserp.auth.sessions import create_session
from crosserp.db.migrate import upgrade_head
from crosserp.db.repo.users import create_user, get_by_username
from crosserp.db.schema import (
    AdCampaign,
    Approval,
    CrmCustomer,
    InventoryAlert,
    KbPage,
    ModelConfigRecord,
    OrderException,
    ProfitSnapshot,
    PurchaseOrder,
    SalesOrder,
    Shipment,
    Sku,
    SkuCost,
    StockBalance,
    Store,
    UserSession,
    Voucher,
    Warehouse,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.demo.realistic_seed import force_reset_demo_dataset
from crosserp.iam.service import IAMService
from crosserp.ontology.catalog import load_catalog
from crosserp.platform.permissions import DefaultPermissionService, PermissionDenied
from crosserp.platform.principal import ActorType, Principal
from crosserp.web.app import create_app


def _count(session: Session, model: type[object]) -> int:
    val = session.scalar(select(func.count()).select_from(model))
    return 0 if val is None else int(val)


def test_force_reset_demo_dataset_wipes_dirty_and_preserves_ai_and_admin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CROSSERP_SECRET_KEY", "test-master-key-for-seed-preserve-2026")
    db_file = tmp_path / "seed_reset.db"
    db_url = sqlite_file_url(db_file)
    upgrade_head(db_url)
    engine = make_engine(db_url)

    try:
        stats1 = force_reset_demo_dataset(engine, db_url)
        assert stats1["stores"] == 5
        assert stats1["skusTotal"] == 12

        now = datetime.now(UTC)
        with Session(engine) as session, session.begin():
            admin_row = get_by_username(session, "admin")
            assert admin_row is not None
            keyring = SecretKeyRing.from_env()
            key_ver, cipher = keyring.encrypt(
                "sk-demo-preserve-key-9876", aad=DEFAULT_MODEL_CONFIG_AAD
            )
            masked = "sk-****9876"
            session.add(
                ModelConfigRecord(
                    id=uuid.uuid4(),
                    config_key="default",
                    base_url="https://example.invalid/v1",
                    model="auto",
                    api_key_ciphertext=cipher,
                    masked_api_key=masked,
                    key_version=key_ver,
                    temperature_text="0.2",
                    max_tokens=2048,
                    revision=3,
                    last_test_at=now,
                    last_test_ok=True,
                    updated_by=admin_row.id,
                    updated_at=now,
                )
            )
            token = create_session(
                session, admin_row, ip="127.0.0.1", user_agent="pytest", hours=24
            )
            assert len(token.value) > 10

            # 注入模拟后发生的脏商品与脏订单
            store_row = session.scalar(select(Store).limit(1))
            assert store_row is not None
            session.add(
                Sku(
                    id=uuid.uuid4(),
                    store_id=store_row.id,
                    platform_sku="DIRTY-PLAT-999",
                    internal_sku="DIRTY-SKU-999",
                    title="重启前临时脏商品",
                    aliases_json=[],
                    source_refs_json=[],
                    active=True,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                SalesOrder(
                    id=uuid.uuid4(),
                    store_id=store_row.id,
                    order_no="DIRTY-SO-999",
                    ordered_at=now,
                    status="pending",
                    fulfillment="FBA",
                    refund_amount_minor=Decimal("0.0000"),
                    currency="USD",
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )

        # 二次强制重置 (模拟重启)
        force_reset_demo_dataset(engine, db_url)

        with Session(engine) as session:
            assert session.scalar(select(Sku).where(Sku.internal_sku == "DIRTY-SKU-999")) is None
            assert (
                session.scalar(select(SalesOrder).where(SalesOrder.order_no == "DIRTY-SO-999"))
                is None
            )

            assert _count(session, Sku) == 12
            assert _count(session, Warehouse) == 6
            assert _count(session, StockBalance) == 18
            assert _count(session, InventoryAlert) == 3
            assert _count(session, OrderException) == 4
            assert _count(session, PurchaseOrder) == 4
            assert _count(session, Shipment) == 2
            assert _count(session, Voucher) == 3
            assert _count(session, Approval) == 2
            assert _count(session, AdCampaign) == 4
            assert _count(session, CrmCustomer) == 3
            assert _count(session, KbPage) == 4
            assert _count(session, ProfitSnapshot) >= 12
            assert verify_chain(session).ok is True

            cfg = session.scalar(
                select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default")
            )
            assert cfg is not None
            assert cfg.model == "auto"
            assert cfg.masked_api_key == masked
            assert (
                SecretKeyRing.from_env().decrypt(
                    cfg.api_key_ciphertext or "", aad=DEFAULT_MODEL_CONFIG_AAD
                )
                == "sk-demo-preserve-key-9876"
            )

            admin_after = get_by_username(session, "admin")
            assert admin_after is not None
            active_sessions = list(
                session.scalars(
                    select(UserSession).where(
                        UserSession.user_id == admin_after.id,
                        UserSession.expires_at > datetime.now(UTC) - timedelta(minutes=1),
                    )
                )
            )
            assert len(active_sessions) == 1
    finally:
        engine.dispose()


def test_copilot_rich_citations_ui_commands_and_full_actions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "copilot_full.db"
    db_url = sqlite_file_url(db_file)
    monkeypatch.setenv("CROSSERP_DATABASE_URL", db_url)
    monkeypatch.setenv("CROSSERP_FILES_DIR", str(tmp_path / "files"))
    monkeypatch.setenv("CROSSERP_LEGACY_JINJA_ENABLED", "false")
    monkeypatch.setenv("CROSSERP_FORCE_DEMO_SEED", "true")

    app = create_app(db_url, file_storage_dir=tmp_path / "files")
    engine = app.state.database_engine
    perm_srv = DefaultPermissionService(IAMService(engine))
    catalog = load_catalog()

    try:
        with TestClient(app) as client:
            login_resp = client.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": "CrossERP-2026!"},
            )
            assert login_resp.status_code == 200

            dash_home = client.get("/api/v1/dashboard/home")
            assert dash_home.status_code == 200
            home_data = dash_home.json()
            assert home_data["todoCount"] > 0
            assert home_data["alertCount"] == 3
            assert home_data["shipmentInTransitCount"] == 2
            assert home_data["inventoryValue"]["amountMinor"] > 0

        with Session(engine) as session, session.begin():
            admin_user = get_by_username(session, "admin")
            assert admin_user is not None
            viewer_user = create_user(
                session,
                username="readonly-viewer",
                password="Viewer-Pass-2026!",
                roles=(Role.VIEWER,),
            )
            admin_principal = Principal(
                user_id=admin_user.id,
                roles=frozenset(r.value for r in Role),
                session_id="copilot-test-admin",
                actor_type=ActorType.AGENT,
                agent_id="copilot-agent",
                on_behalf_of=admin_user.id,
                channel="web",
            )
            viewer_principal = Principal(
                user_id=viewer_user.id,
                roles=frozenset({Role.VIEWER.value}),
                session_id="copilot-test-viewer",
                actor_type=ActorType.AGENT,
                agent_id="copilot-agent",
                on_behalf_of=viewer_user.id,
                channel="web",
            )

            # 1) 富数据源引用检查
            profit_out, profit_cites = query_profit_list(
                session,
                principal=admin_principal,
                permission_service=perm_srv,
                store_name=None,
                period=None,
                sku="保温杯",
                limit=10,
            )
            assert len(profit_out["items"]) >= 1
            assert profit_cites[0]["href"].startswith("/finance/profit/sku/INT-CUP-500")
            assert profit_cites[0]["entityLabel"] == "SKU 利润快照"

            orders_out, order_cites = query_orders(
                session,
                principal=admin_principal,
                permission_service=perm_srv,
                order_no="SO-US-2026-9901",
                sku=None,
                store_name=None,
                status=None,
                exceptions_only=True,
                limit=10,
            )
            assert len(orders_out["orderExceptions"]) == 1
            assert order_cites[0]["href"] == "/orders/exceptions?q=SO-US-2026-9901"

            # 2) crosserp_ui 页面跳转与表单预填检查
            nav_profit, _ = execute_ui_command(
                session,
                principal=admin_principal,
                permission_service=perm_srv,
                arguments={"command": "navigate", "target": "sku_profit", "keyword": "保温杯"},
            )
            assert nav_profit["uiAction"]["type"] == "navigate"
            assert "/finance/profit/sku/INT-CUP-500" in nav_profit["uiAction"]["href"]

            open_sku_form, _ = execute_ui_command(
                session,
                principal=admin_principal,
                permission_service=perm_srv,
                arguments={
                    "command": "open_form",
                    "formTarget": "sku",
                    "fields": {
                        "internalSku": "INT-PRE-01",
                        "title": "AI 预填商品",
                        "brandName": "AeroSip",
                        "categoryName": "保温杯壶",
                    },
                },
            )
            assert open_sku_form["uiAction"]["type"] == "open_form"
            assert open_sku_form["uiAction"]["href"] == "/catalog/skus"
            assert "brandId" in open_sku_form["uiAction"]["fields"]
            assert "categoryId" in open_sku_form["uiAction"]["fields"]

            # 3) 全权限受控执行检查: Sku.create / Sku.update / Category / Warehouse / Supplier / PO
            run_id = uuid.uuid4()
            sku_created, _ = execute_controlled_action(
                session,
                catalog=catalog,
                principal=admin_principal,
                permission_service=perm_srv,
                run_id=run_id,
                arguments={
                    "action": "Sku.create",
                    "internalSku": "INT-AI-BAG-99",
                    "title": "AI 创建防泼水通勤包",
                    "brandName": "UrbanTrail",
                    "categoryName": "通勤收纳",
                    "unitCost": "18.50",
                },
            )
            assert sku_created["ok"] is True
            assert sku_created["undoId"] is not None
            assert sku_created["uiAction"]["href"] == f"/catalog/skus/{sku_created['skuId']}"
            assert (
                session.scalar(select(SkuCost).where(SkuCost.internal_sku == "INT-AI-BAG-99"))
                is not None
            )

            sku_updated, _ = execute_controlled_action(
                session,
                catalog=catalog,
                principal=admin_principal,
                permission_service=perm_srv,
                run_id=run_id,
                arguments={
                    "action": "Sku.update",
                    "internalSku": "INT-AI-BAG-99",
                    "title": "AI 更新防泼水通勤包 Pro",
                },
            )
            assert sku_updated["ok"] is True

            cat_created, _ = execute_controlled_action(
                session,
                catalog=catalog,
                principal=admin_principal,
                permission_service=perm_srv,
                run_id=run_id,
                arguments={"action": "Category.create", "name": "AI新建户外装备"},
            )
            assert cat_created["ok"] is True

            wh_created, _ = execute_controlled_action(
                session,
                catalog=catalog,
                principal=admin_principal,
                permission_service=perm_srv,
                run_id=run_id,
                arguments={
                    "action": "Warehouse.create",
                    "name": "苏州自营备货仓",
                    "kind": "domestic",
                    "country": "CN",
                },
            )
            assert wh_created["ok"] is True

            sup_submitted, _ = execute_controlled_action(
                session,
                catalog=catalog,
                principal=admin_principal,
                permission_service=perm_srv,
                run_id=run_id,
                arguments={"action": "Supplier.create", "name": "宁波测试包装厂"},
            )
            assert sup_submitted["mode"] == "submitted_for_approval"
            assert sup_submitted["approvalId"] is not None

            po_created, _ = execute_controlled_action(
                session,
                catalog=catalog,
                principal=admin_principal,
                permission_service=perm_srv,
                run_id=run_id,
                arguments={
                    "action": "PurchaseOrder.create",
                    "supplierName": "永康市星耀不锈钢制品厂",
                    "internalSku": "INT-CUP-500",
                    "qty": 50,
                    "unitPrice": "45.00",
                },
            )
            assert po_created["ok"] is True
            assert po_created["purchaseOrderId"] is not None

            # 4) 只读 VIEWER 账号权限继承拦截
            with pytest.raises(PermissionDenied):
                execute_controlled_action(
                    session,
                    catalog=catalog,
                    principal=viewer_principal,
                    permission_service=perm_srv,
                    run_id=run_id,
                    arguments={
                        "action": "Sku.create",
                        "internalSku": "INT-FORBIDDEN-01",
                        "title": "越权新建商品",
                    },
                )
    finally:
        engine.dispose()
