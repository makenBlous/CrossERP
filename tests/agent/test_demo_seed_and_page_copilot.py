"""强制全套真实模拟数据重启重置、富数据源引用与页面助理全能力单测。"""

from __future__ import annotations

import json
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import uvicorn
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
    AgentMessage,
    AgentThread,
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
        assert stats1["skusTotal"] == 60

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

            assert _count(session, Sku) == 60
            assert _count(session, Warehouse) == 9
            assert _count(session, StockBalance) == 96
            assert _count(session, InventoryAlert) == 10
            assert _count(session, OrderException) == 12
            assert _count(session, PurchaseOrder) == 18
            assert _count(session, Shipment) == 12
            assert _count(session, Voucher) == 20
            assert _count(session, Approval) == 8
            assert _count(session, AdCampaign) == 12
            assert _count(session, CrmCustomer) == 15
            assert _count(session, KbPage) == 8
            assert _count(session, ProfitSnapshot) == 78
            assert verify_chain(session).ok is True

            # 严禁演示商品名称残留生硬玩具 emoji
            toy_emojis = ("👜", "💧", "📦", "☕", "🎧", "🔌", "💡", "🍵", "📒", "💻", "👕")
            for sku_title in session.scalars(select(Sku.title)):
                assert all(em not in sku_title for em in toy_emojis)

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
            assert home_data["alertCount"] == 8
            assert home_data["shipmentInTransitCount"] == 4
            assert home_data["inventoryValue"]["amountMinor"] > 0

            # 对首批种子 SKU 执行直改保存, 验证 EntityVersion 基线同步后无 409 冲突
            csrf = login_resp.json()["csrfToken"]
            first_sku_resp = client.get("/api/v1/catalog/skus", params={"pageSize": 1})
            assert first_sku_resp.status_code == 200
            first_sku = first_sku_resp.json()["items"][0]
            patch_resp = client.patch(
                f"/api/v1/catalog/skus/{first_sku['id']}",
                json={
                    "title": f"{first_sku['title']}-复核",
                    "expectedVersion": first_sku["version"],
                },
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": "seed-sku-patch-1"},
            )
            assert patch_resp.status_code == 200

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


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_concurrent_slow_llm_stream_does_not_lock_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """慢速流式 LLM 推理并发期间, 同会话并发对话与读写接口不得触发 database is locked 500."""
    monkeypatch.setenv("CROSSERP_SECRET_KEY", "test-master-key-for-wal-concurrency-2026")
    db_file = tmp_path / "concurrent_wal.db"
    db_url = sqlite_file_url(db_file)
    monkeypatch.setenv("CROSSERP_DATABASE_URL", db_url)
    monkeypatch.setenv("CROSSERP_FILES_DIR", str(tmp_path / "files"))
    monkeypatch.setenv("CROSSERP_LEGACY_JINJA_ENABLED", "false")
    monkeypatch.setenv("CROSSERP_FORCE_DEMO_SEED", "true")

    class _SlowSseHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

        def do_POST(self) -> None:
            length_raw = self.headers.get("Content-Length")
            length = int(length_raw) if length_raw is not None else 0
            if length > 0:
                _ = self.rfile.read(length)
            time.sleep(1.2)
            payload_chunk = json.dumps(
                {
                    "id": "chatcmpl-slow-1",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "并发慢响应测试完成"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 6},
                },
                ensure_ascii=False,
            )
            body = f"data: {payload_chunk}\n\ndata: [DONE]\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    llm_port = _pick_free_port()
    llm_srv = ThreadingHTTPServer(("127.0.0.1", llm_port), _SlowSseHandler)
    llm_thread = threading.Thread(target=llm_srv.serve_forever, daemon=True)
    llm_thread.start()

    app = create_app(db_url, file_storage_dir=tmp_path / "files")
    engine = app.state.database_engine
    admin_id_str = ""
    try:
        with Session(engine) as session, session.begin():
            admin_user = get_by_username(session, "admin")
            assert admin_user is not None
            admin_id_str = str(admin_user.id)
            key_ver, cipher = SecretKeyRing.from_env().encrypt(
                "sk-slow-concurrent-test-key", aad=DEFAULT_MODEL_CONFIG_AAD
            )
            session.add(
                ModelConfigRecord(
                    id=uuid.uuid4(),
                    config_key="default",
                    base_url=f"http://127.0.0.1:{llm_port}/v1",
                    model="slow-concurrent-v1",
                    api_key_ciphertext=cipher,
                    masked_api_key="sk-****-key",
                    key_version=key_ver,
                    temperature_text="0.2",
                    max_tokens=512,
                    revision=1,
                    last_test_at=datetime.now(UTC),
                    last_test_ok=True,
                    updated_by=admin_user.id,
                    updated_at=datetime.now(UTC),
                )
            )

        app_port = _pick_free_port()
        uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=app_port, log_level="warning")
        uv_srv = uvicorn.Server(uv_cfg)
        uv_thread = threading.Thread(target=uv_srv.run, daemon=True)
        uv_thread.start()
        try:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    if s.connect_ex(("127.0.0.1", app_port)) == 0:
                        break
                time.sleep(0.05)

            base = f"http://127.0.0.1:{app_port}"
            with httpx.Client(base_url=base, timeout=30.0) as setup_client:
                login_res = setup_client.post(
                    "/api/v1/auth/login",
                    json={"username": "admin", "password": "CrossERP-2026!"},
                )
                assert login_res.status_code == 200
                cookies = dict(setup_client.cookies)
                csrf = cookies["crosserp_csrf"]
                thread_res = setup_client.post(
                    "/api/v1/agent/threads",
                    json={"title": "并发去锁测试会话"},
                    headers={"X-CSRF-Token": csrf, "Idempotency-Key": "conc-thread-1"},
                )
                assert thread_res.status_code == 201
                thread_id = str(thread_res.json()["id"])

            def _send_chat(idx: int) -> int:
                with httpx.Client(base_url=base, cookies=cookies, timeout=30.0) as cli:
                    r = cli.post(
                        f"/api/v1/agent/threads/{thread_id}/messages",
                        json={
                            "content": f"并发提问 {idx}",
                            "initiator": {"userId": admin_id_str, "role": "admin"},
                            "stream": True,
                        },
                        headers={
                            "X-CSRF-Token": csrf,
                            "Idempotency-Key": f"conc-msg-{idx}-{uuid.uuid4()}",
                        },
                    )
                    return r.status_code

            def _burst_reads() -> list[int]:
                statuses: list[int] = []
                with httpx.Client(base_url=base, cookies=cookies, timeout=15.0) as cli:
                    for _ in range(5):
                        statuses.append(cli.get("/api/v1/auth/me").status_code)
                        statuses.append(cli.get("/api/v1/catalog/skus").status_code)
                return statuses

            def _write_brand() -> int:
                with httpx.Client(base_url=base, cookies=cookies, timeout=15.0) as cli:
                    r = cli.post(
                        "/api/v1/catalog/brands",
                        json={"name": f"并发品牌-{uuid.uuid4().hex[:6]}"},
                        headers={
                            "X-CSRF-Token": csrf,
                            "Idempotency-Key": f"conc-brand-{uuid.uuid4()}",
                        },
                    )
                    return r.status_code

            with ThreadPoolExecutor(max_workers=4) as pool:
                f_chat1 = pool.submit(_send_chat, 1)
                time.sleep(0.08)
                f_chat2 = pool.submit(_send_chat, 2)
                f_reads = pool.submit(_burst_reads)
                f_brand = pool.submit(_write_brand)

                assert f_chat1.result(timeout=30) == 200
                assert f_chat2.result(timeout=30) == 200
                assert all(code == 200 for code in f_reads.result(timeout=20))
                assert f_brand.result(timeout=20) == 201
        finally:
            uv_srv.should_exit = True
            uv_thread.join(timeout=5.0)
    finally:
        llm_srv.shutdown()
        llm_srv.server_close()
        engine.dispose()


def test_multi_turn_history_window_and_page_context_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证多轮会话历史按滑动窗口注入模型 messages 且每轮实时同步 pageContext."""
    monkeypatch.setenv("CROSSERP_SECRET_KEY", "test-master-key-multi-turn-window-2026")
    monkeypatch.setenv("CROSSERP_AGENT_MAX_HISTORY_TURNS", "2")
    db_file = tmp_path / "multi_turn_window.db"
    db_url = sqlite_file_url(db_file)
    monkeypatch.setenv("CROSSERP_DATABASE_URL", db_url)
    monkeypatch.setenv("CROSSERP_FILES_DIR", str(tmp_path / "files"))
    monkeypatch.setenv("CROSSERP_LEGACY_JINJA_ENABLED", "false")
    monkeypatch.setenv("CROSSERP_FORCE_DEMO_SEED", "true")

    captured_requests: list[list[dict[str, object]]] = []

    class _CaptureSseHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

        def do_POST(self) -> None:
            length_raw = self.headers.get("Content-Length")
            length = int(length_raw) if length_raw is not None else 0
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            req_json = json.loads(raw_body.decode("utf-8"))
            req_msgs = req_json["messages"]
            captured_requests.append(list(req_msgs))
            turn_no = len(captured_requests)
            chunk = json.dumps(
                {
                    "id": f"chatcmpl-turn-{turn_no}",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": f"第{turn_no}轮答复完成"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 15, "completion_tokens": 8},
                },
                ensure_ascii=False,
            )
            body = f"data: {chunk}\n\ndata: [DONE]\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    llm_port = _pick_free_port()
    llm_srv = ThreadingHTTPServer(("127.0.0.1", llm_port), _CaptureSseHandler)
    llm_thread = threading.Thread(target=llm_srv.serve_forever, daemon=True)
    llm_thread.start()

    app = create_app(db_url, file_storage_dir=tmp_path / "files")
    engine = app.state.database_engine
    try:
        with Session(engine) as session, session.begin():
            admin_user = get_by_username(session, "admin")
            assert admin_user is not None
            admin_id_str = str(admin_user.id)
            key_ver, cipher = SecretKeyRing.from_env().encrypt(
                "sk-multi-turn-test-key", aad=DEFAULT_MODEL_CONFIG_AAD
            )
            session.add(
                ModelConfigRecord(
                    id=uuid.uuid4(),
                    config_key="default",
                    base_url=f"http://127.0.0.1:{llm_port}/v1",
                    model="multi-turn-test-v1",
                    api_key_ciphertext=cipher,
                    masked_api_key="sk-****-key",
                    key_version=key_ver,
                    temperature_text="0.2",
                    max_tokens=512,
                    revision=1,
                    last_test_at=datetime.now(UTC),
                    last_test_ok=True,
                    updated_by=admin_user.id,
                    updated_at=datetime.now(UTC),
                )
            )

        with TestClient(app) as client:
            login_res = client.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": "CrossERP-2026!"},
            )
            assert login_res.status_code == 200
            csrf = client.cookies["crosserp_csrf"]
            th_res = client.post(
                "/api/v1/agent/threads",
                json={
                    "title": "多轮上下文校验",
                    "pageContext": {"pageName": "首页", "route": "/dashboard"},
                },
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": "mt-thread-1"},
            )
            assert th_res.status_code == 201
            thread_id = th_res.json()["id"]

            prompts = [
                ("第一轮: 请查 INT-CUP-500", {"pageName": "商品列表", "route": "/catalog/skus"}),
                (
                    "第二轮: 继续看它的利润",
                    {"pageName": "单品利润", "route": "/finance/profit/sku/INT-CUP-500"},
                ),
                ("第三轮: 查看它的异常单", {"pageName": "异常订单", "route": "/orders/exceptions"}),
                ("第四轮: 总结以上信息", {"pageName": "审批中心", "route": "/approvals"}),
            ]
            for idx, (text, page_ctx) in enumerate(prompts, start=1):
                resp = client.post(
                    f"/api/v1/agent/threads/{thread_id}/messages",
                    json={
                        "content": text,
                        "initiator": {"userId": admin_id_str, "role": "admin"},
                        "stream": False,
                        "pageContext": page_ctx,
                    },
                    headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"mt-msg-{idx}"},
                )
                assert resp.status_code == 200

        assert len(captured_requests) == 4
        # 第 2 轮携带 system + <durable_context_data> + 第1轮 user/assistant + 第2轮 user (共 5 条)
        turn2_msgs = captured_requests[1]
        assert len(turn2_msgs) == 5
        u1_text, a1_text, u2_text = (
            str(turn2_msgs[2]["content"]),
            str(turn2_msgs[3]["content"]),
            str(turn2_msgs[4]["content"]),
        )
        assert "第一轮: 请查 INT-CUP-500" in u1_text
        assert "第1轮答复完成" in a1_text
        assert "第二轮: 继续看它的利润" in u2_text

        # 原生框架上下文连续衔接: 4 轮注入(1 system + 1 durable_context + 6 历史 + 1 当前 = 9 条)
        turn4_msgs = captured_requests[3]
        assert len(turn4_msgs) == 9
        joined_turn4 = "\n".join(str(m["content"]) for m in turn4_msgs)
        assert "第一轮: 请查 INT-CUP-500" in joined_turn4
        assert "第二轮: 继续看它的利润" in joined_turn4
        assert "第三轮: 查看它的异常单" in joined_turn4
        assert "第四轮: 总结以上信息" in str(turn4_msgs[-1]["content"])
        assert "/approvals" in str(turn4_msgs[-1]["content"])

        with Session(engine) as session:
            th_row = session.get(AgentThread, uuid.UUID(thread_id))
            assert th_row is not None
            assert th_row.page_context_json["route"] == "/approvals"
            msg_count = session.scalar(
                select(func.count())
                .select_from(AgentMessage)
                .where(AgentMessage.thread_id == uuid.UUID(thread_id))
            )
            assert int(msg_count or 0) == 8
    finally:
        llm_srv.shutdown()
        llm_srv.server_close()
        engine.dispose()
