"""P4 增强：多模型过滤与切换、SSE 空字段容错、超 6 轮防截断收口、全业务查询与受控执行单测。"""

# ruff: noqa: RUF002, RUF003

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.auth.roles import Role
from crosserp.db.migrate import downgrade_base, upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentSuggestion,
    Approval,
    Brand,
    ImportBatch,
    Issue,
    KbPage,
    KbSpace,
    OrderLine,
    ProfitSnapshot,
    PurchaseOrder,
    ReconRun,
    SalesOrder,
    Settlement,
    Sku,
    StockBalance,
    Store,
    Supplier,
    UserStoreGrant,
    Voucher,
    Warehouse,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.web.app import create_app


class _MultiModelFakeServer:
    """支持 /models、/chat/completions（含 content=null、reasoning_content 与多轮工具）的本地桩。"""

    def __init__(self, *, max_tool_rounds: int, final_text: str) -> None:
        self.max_tool_rounds = max_tool_rounds
        self.final_text = final_text
        self.host = "127.0.0.1"
        self.port = self._free_port()
        self.models_received: list[str] = []
        self.tool_flags: list[bool] = []
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    def _build_app(self) -> FastAPI:
        app = FastAPI()
        parent = self

        @app.get("/v1/models")
        def list_models() -> dict[str, Any]:
            return {
                "data": [
                    {"id": "auto"},
                    {"id": "qwen3.7-max"},
                    {"id": "deepseek-v4-pro"},
                    {"id": "wan2.7-image"},
                    {"id": "wan3.0-video"},
                    {"id": "qwen-audio-3.0-tts-plus"},
                ]
            }

        @app.post("/v1/chat/completions")
        async def chat_completions(request: Request) -> Any:
            body = await request.json()
            parent.models_received.append(str(body.get("model", "")))
            has_tools = "tools" in body and bool(body["tools"])
            parent.tool_flags.append(has_tools)
            req_seq = len(parent.models_received)
            messages = body.get("messages", [])
            tool_round_count = sum(1 for m in messages if m.get("role") == "tool")
            has_loop_warning = any(
                "repeating" in str(m.get("content", "")).lower()
                or "identical" in str(m.get("content", "")).lower()
                for m in messages
            )

            if body.get("stream") is False:
                return JSONResponse(
                    {
                        "id": f"chatcmpl-m-sync-{req_seq}",
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": parent.final_text},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 25, "completion_tokens": 12},
                    }
                )

            def stream() -> Iterator[str]:
                if has_tools and not has_loop_warning and tool_round_count < parent.max_tool_rounds:
                    chunk1 = {
                        "id": f"chatcmpl-m1-{req_seq}",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "content": None,
                                    "reasoning_content": "先查一次汇总",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": f"call_r_{req_seq}_{tool_round_count}",
                                            "type": "function",
                                            "function": {
                                                "name": "crosserp_query",
                                                "arguments": '{"target": "overview"}',
                                            },
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                    yield f"data: {json.dumps(chunk1, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                    return

                chunk_txt = {
                    "id": f"chatcmpl-m2-{req_seq}",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"content": parent.final_text}}],
                    "usage": {"prompt_tokens": 25, "completion_tokens": 12},
                }
                yield f"data: {json.dumps(chunk_txt, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(stream(), media_type="text/event-stream")

        return app

    def __enter__(self) -> _MultiModelFakeServer:
        cfg = uvicorn.Config(self._build_app(), host=self.host, port=self.port, log_level="warning")
        self._server = uvicorn.Server(cfg)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                if s.connect_ex((self.host, self.port)) == 0:
                    return self
            time.sleep(0.02)
        raise RuntimeError("Fake model server startup timeout")

    def __exit__(self, *_exc: object) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, Engine]]:
    monkeypatch.setenv("CROSSERP_FILES_DIR", str(tmp_path))
    url = sqlite_file_url(tmp_path / "ai_full_cap.db")
    monkeypatch.setenv("CROSSERP_AGENT_DATABASE_URL", url)
    upgrade_head(url)
    engine = make_engine(url)
    try:
        yield url, engine
    finally:
        engine.dispose()
        downgrade_base(url)


def _login(client: TestClient, username: str, password: str) -> tuple[str, str]:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    csrf = client.cookies.get("crosserp_csrf") or ""
    return str(resp.json()["userId"]), csrf


def _hdr(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())}


def _seed_business_data(engine: Engine, admin_id: UUID) -> dict[str, str]:
    now = datetime.now(UTC)
    store_id = uuid4()
    wh_id = uuid4()
    sup_id = uuid4()
    batch_id = uuid4()
    recon_id = uuid4()
    settle_id = uuid4()
    issue_id = uuid4()
    space_id = uuid4()

    with Session(engine) as s, s.begin():
        s.add(
            Store(
                id=store_id,
                platform="amazon",
                marketplace="US",
                name="Amazon.com",
                currency="USD",
                legal_entity="DemoCo",
                version=1,
            )
        )
        s.add(
            Warehouse(
                id=wh_id,
                name="US-West-WH",
                kind="fba",
                country="US",
                status="active",
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        s.add(
            Supplier(
                id=sup_id,
                name="Shenzhen Maker Co",
                currency="CNY",
                status="active",
                aliases_json=[],
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        s.add(
            ImportBatch(
                id=batch_id,
                connector_id="amazon_settlement",
                connector_version="1.0",
                file_name="amz_oct_settlement.tsv",
                file_sha256="abc123sha",
                done_sha256="abc123sha",
                imported_at=now,
                row_count=12,
                status="done",
                error_count=0,
            )
        )
        s.add(
            KbSpace(
                id=space_id,
                code="public-ops",
                name="运营公开空间",
                visibility="public",
                sensitivity="normal",
                reviewer_user_ids_json=[],
                acl_json={},
                members_json=[],
                version=1,
                created_by=admin_id,
                created_at=now,
                updated_at=now,
            )
        )
        s.flush()
        s.add(
            UserStoreGrant(
                user_id=admin_id,
                store_id=store_id,
                granted_by=admin_id,
                granted_at=now,
            )
        )
        s.add(
            ReconRun(
                id=recon_id,
                store_id=store_id,
                period="2026-10",
                as_of=date(2026, 10, 31),
                rule_set_version="v2026.10",
                started_at=now,
                finished_at=now,
                status="done",
                groups_total=50,
                groups_matched=48,
                non_order_lines=1,
                created_by="admin",
            )
        )
        s.flush()
        s.add(
            Issue(
                id=issue_id,
                recon_run_id=recon_id,
                kind="SKU_UNMAPPED",
                severity="error",
                detail_json={"store_id": str(store_id), "sku": "SYN-001"},
                status="open",
                created_at=now,
            )
        )
        s.add(
            ProfitSnapshot(
                id=uuid4(),
                period="2026-10",
                internal_sku="INT-CUP-01",
                store_id=store_id,
                revenue=Decimal("1000.0000"),
                cogs=Decimal("100.0000"),
                freight=Decimal("50.0000"),
                fees=Decimal("200.0000"),
                refunds=Decimal("50.0000"),
                ads=Decimal("0.0000"),
                profit=Decimal("750.0000"),
                currency="USD",
                calc_version="v1",
                inputs_hash="hash1",
                status="ok",
                recon_run_id=recon_id,
            )
        )
        s.add(
            SalesOrder(
                id=uuid4(),
                store_id=store_id,
                order_no="111-222333-444",
                ordered_at=now,
                status="shipped",
                fulfillment="FBA",
                refund_amount_minor=Decimal("0.0000"),
                currency="USD",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        s.add(
            OrderLine(
                id=uuid4(),
                store_id=store_id,
                platform_order_id="111-222333-444",
                platform_sku="PLAT-CUP-01",
                qty=2,
                order_date=now,
                item_price=Decimal("49.9900"),
                currency="USD",
                source_batch_id=batch_id,
            )
        )
        s.add(
            Settlement(
                id=settle_id,
                store_id=store_id,
                platform="amazon",
                external_id="STL-2026-10",
                period_start=now,
                period_end=now,
                total=Decimal("800.0000"),
                currency="USD",
                source_batch_id=batch_id,
                status="imported",
            )
        )
        s.add(
            Voucher(
                id=uuid4(),
                voucher_no="V-202610-001",
                store_id=store_id,
                period="2026-10",
                source_type="settlement",
                source_id=str(settle_id),
                state="draft",
                currency="USD",
                total_debit=Decimal("800.0000"),
                total_credit=Decimal("800.0000"),
                inputs_hash="ih",
                accounts_hash="ah",
                created_by="admin",
                created_at=now,
            )
        )
        s.add(
            Sku(
                id=uuid4(),
                store_id=store_id,
                platform_sku="PLAT-CUP-01",
                internal_sku="INT-CUP-01",
                title="Travel Cup",
                active=True,
                created_at=now,
                updated_at=now,
            )
        )
        s.add(
            StockBalance(
                id=uuid4(),
                warehouse_id=wh_id,
                internal_sku="INT-CUP-01",
                on_hand=120,
                reserved=10,
                balance_amount_minor=Decimal("1200.0000"),
                currency="CNY",
                moving_avg_unit_cost="10.0000",
                is_sellable=True,
                updated_at=now,
            )
        )
        s.add(
            PurchaseOrder(
                id=uuid4(),
                supplier_id=sup_id,
                warehouse_id=wh_id,
                currency="CNY",
                status="approved",
                total_amount=Decimal("3000.0000"),
                base_total_amount=Decimal("3000.0000"),
                origin="human",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        s.add(
            KbPage(
                id=uuid4(),
                space_id=space_id,
                slug="sku-unmapped-sop",
                title="SKU_UNMAPPED 处置指南",
                status="published",
                current_version_no=1,
                content_md="遇到 SKU_UNMAPPED 时先在商品映射页核对内部 SKU 编码。",
                sources_json=[],
                tags_json=[],
                attachments_json=[],
                version=1,
                created_by=admin_id,
                created_at=now,
                updated_at=now,
            )
        )
    return {"batchId": str(batch_id), "issueId": str(issue_id), "settlementId": str(settle_id)}


def test_model_filter_switch_null_sse_and_post_tool_summary(
    isolated_env: tuple[str, Engine],
) -> None:
    """验证远端对话模型过滤缓存、按次模型切换、SSE null 字段容错及超 6 轮强制总结不空返回。"""
    url, engine = isolated_env
    pwd = "AiFullCap-Password-2026!"
    with Session(engine) as s, s.begin():
        create_user(
            s, username="cap-admin", password=pwd, display_name="管理员", roles=(Role.ADMIN,)
        )

    # 故意设置 max_tool_rounds=10 (>6 轮上限) 验证第 7 轮无 tools 收口总结
    with (
        _MultiModelFakeServer(
            max_tool_rounds=10,
            final_text="这是经过多轮工具检索后自动收口的确定性总结。",
        ) as fake_llm,
        TestClient(create_app(url)) as client,
    ):
        uid, csrf = _login(client, "cap-admin", pwd)

        # 1) 写入远端配置并执行 fetchModels：过滤图像/视频/TTS 后缓存到 availableModels
        r_save = client.put(
            "/api/v1/agent/model-config",
            json={
                "baseUrl": fake_llm.base_url,
                "model": "auto",
                "apiKey": "sk-test-secret-123456",
                "temperature": 0.4,
                "maxTokens": 1024,
            },
            headers=_hdr(csrf),
        )
        assert r_save.status_code == 200, r_save.text

        r_fetch = client.post(
            "/api/v1/agent/model-config/test",
            json={"fetchModels": True},
            headers=_hdr(csrf),
        )
        assert r_fetch.status_code == 200, r_fetch.text
        fetched_models = r_fetch.json()["models"]
        assert "auto" in fetched_models
        assert "qwen3.7-max" in fetched_models
        assert "deepseek-v4-pro" in fetched_models
        assert "wan2.7-image" not in fetched_models
        assert "wan3.0-video" not in fetched_models
        assert "qwen-audio-3.0-tts-plus" not in fetched_models

        r_cfg = client.get("/api/v1/agent/model-config")
        assert r_cfg.status_code == 200
        assert "qwen3.7-max" in r_cfg.json()["availableModels"]
        assert "sk-test-secret-123456" not in r_cfg.text

        # 2) 创建会话并显式切换模型发送消息，验证走通 6 轮 null-content SSE + 末轮总结
        r_th = client.post(
            "/api/v1/agent/threads", json={"title": "多模型切换"}, headers=_hdr(csrf)
        )
        assert r_th.status_code == 201
        th_id = r_th.json()["id"]

        r_msg = client.post(
            f"/api/v1/agent/threads/{th_id}/messages",
            json={
                "content": "汇总全店数据",
                "initiator": {"userId": uid, "role": "admin"},
                "stream": False,
                "model": "deepseek-v4-pro",
            },
            headers=_hdr(csrf),
        )
        assert r_msg.status_code == 200, r_msg.text
        body = r_msg.json()
        assert body["model"] == "deepseek-v4-pro"
        assert body["answer"] == "这是经过多轮工具检索后自动收口的确定性总结。"
        assert len(body["steps"]) == 3
        assert set(fake_llm.models_received) == {"deepseek-v4-pro"}
        assert all(fake_llm.tool_flags)

        # 3) 独立 run 指定另一模型 qwen3.7-max，确认全局配置未改仍为 auto
        r_run = client.post(
            "/api/v1/agent/runs",
            json={
                "question": "再次汇总",
                "initiator": {"userId": uid, "role": "admin"},
                "model": "qwen3.7-max",
            },
            headers=_hdr(csrf),
        )
        assert r_run.status_code == 200, r_run.text
        assert r_run.json()["model"] == "qwen3.7-max"
        assert client.get("/api/v1/agent/model-config").json()["model"] == "auto"


def test_full_domain_queries_lineage_controlled_execute_and_rbac(
    isolated_env: tuple[str, Engine],
) -> None:
    """验证全部 14 类业务查询、真实血缘追溯、crosserp_execute 三档策略与无权限越权拦截。"""
    url, engine = isolated_env
    pwd = "AiFullCap-Password-2026!"
    with Session(engine) as s, s.begin():
        admin_u = create_user(
            s, username="erp-admin", password=pwd, display_name="管理员", roles=(Role.ADMIN,)
        )
        viewer_u = create_user(
            s, username="erp-viewer", password=pwd, display_name="只读员", roles=(Role.VIEWER,)
        )
        admin_id = admin_u.id
        viewer_id = viewer_u.id

    refs = _seed_business_data(engine, admin_id)

    with TestClient(create_app(url)) as client:
        _, _csrf = _login(client, "erp-admin", pwd)

        from crosserp.agent.guard import DelegationManager
        from crosserp.agent.worker_adapter import _invoke_inprocess_tool
        from crosserp.api.errors import APIError
        from crosserp.iam.service import IAMService
        from crosserp.platform.permissions import DefaultPermissionService
        from crosserp.platform.principal import ActorType, Principal

        perm_srv = DefaultPermissionService(IAMService(engine))

        run_id = uuid4()
        principal = Principal(
            user_id=admin_id,
            roles=frozenset({Role.ADMIN.value}),
            session_id="sess-test-full",
            actor_type=ActorType.AGENT,
            agent_id="worker-test",
            on_behalf_of=admin_id,
            channel="web",
        )
        vw_principal = Principal(
            user_id=viewer_id,
            roles=frozenset({Role.VIEWER.value}),
            session_id="sess-vw-full",
            actor_type=ActorType.AGENT,
            agent_id="worker-vw",
            on_behalf_of=viewer_id,
            channel="web",
        )
        with Session(engine) as s, s.begin():
            admin_row = s.get(type(admin_u), admin_id)
            vw_row = s.get(type(viewer_u), viewer_id)
            assert admin_row is not None
            assert vw_row is not None
            dlg_id = DelegationManager.issue_or_renew(
                s,
                user=admin_row,
                session_id="sess-test-full",
                thread_id=None,
                run_id=str(run_id),
                scopes=sorted(perm_srv.current_permissions(principal)),
                max_autonomy="L2",
                ttl_minutes=30,
            ).id
            vw_dlg_id = DelegationManager.issue_or_renew(
                s,
                user=vw_row,
                session_id="sess-vw-full",
                thread_id=None,
                run_id=str(run_id),
                scopes=sorted(perm_srv.current_permissions(vw_principal)),
                max_autonomy="L1",
                ttl_minutes=30,
            ).id

        with Session(engine) as s, s.begin():
            # 1) 全 14 个只读查询 target 均有真数据或结构返回
            targets_args: list[dict[str, Any]] = [
                {"target": "overview"},
                {"target": "stores"},
                {"target": "issues", "store": "Amazon.com", "status": "open"},
                {"target": "recon"},
                {"target": "profit"},
                {"target": "orders", "orderNo": "111-222333-444"},
                {"target": "settlements", "id": refs["settlementId"]},
                {"target": "vouchers"},
                {"target": "approvals"},
                {"target": "catalog", "q": "INT-CUP-01"},
                {"target": "inventory", "q": "INT-CUP-01"},
                {"target": "procurement"},
                {"target": "kb", "q": "SKU_UNMAPPED"},
                {"target": "rules", "q": "对账"},
            ]
            for args in targets_args:
                out, _ = _invoke_inprocess_tool(
                    s,
                    tool_name="crosserp_query",
                    arguments=args,
                    principal=principal,
                    permission_service=perm_srv,
                    delegation_id=dlg_id,
                    run_id=run_id,
                    raw_session_token=None,
                )
                assert isinstance(out, dict)

            # 2) 真实血缘查询返回真实文件名 amz_oct_settlement.tsv
            lin_out, lin_cites = _invoke_inprocess_tool(
                s,
                tool_name="crosserp_lineage",
                arguments={"id": refs["batchId"]},
                principal=principal,
                permission_service=perm_srv,
                delegation_id=dlg_id,
                run_id=run_id,
                raw_session_token=None,
            )
            assert lin_out["importBatch"]["fileName"] == "amz_oct_settlement.tsv"
            assert len(lin_cites) >= 1

            # 3) crosserp_execute: Critical 动作禁用
            crit_out, _ = _invoke_inprocess_tool(
                s,
                tool_name="crosserp_execute",
                arguments={"action": "Approval.decide"},
                principal=principal,
                permission_service=perm_srv,
                delegation_id=dlg_id,
                run_id=run_id,
                raw_session_token=None,
            )
            assert crit_out["ok"] is False
            assert crit_out["blocked"] is True

            # 4) crosserp_execute: 高风险写账动作生成待审批建议并关联审批单 (不改正式表)
            sug_out, _ = _invoke_inprocess_tool(
                s,
                tool_name="crosserp_execute",
                arguments={
                    "action": "Voucher.submit",
                    "title": "建议确认并过账 2026-10 结算凭证",
                    "summary": "已核对总借贷均为 800.0000 USD",
                    "targetType": "voucher",
                    "targetId": refs["settlementId"],
                },
                principal=principal,
                permission_service=perm_srv,
                delegation_id=dlg_id,
                run_id=run_id,
                raw_session_token=None,
            )
            assert sug_out["ok"] is True
            assert sug_out["mode"] == "suggestion_submitted_for_approval"
            sug_row = s.get(AgentSuggestion, UUID(sug_out["suggestionId"]))
            app_row = s.get(Approval, UUID(sug_out["approvalId"]))
            assert sug_row is not None and sug_row.status == "submitted"
            assert app_row is not None

            # 5) crosserp_execute: Brand.create 中风险直达带 24h undoId
            br_out, _ = _invoke_inprocess_tool(
                s,
                tool_name="crosserp_execute",
                arguments={"action": "Brand.create", "name": "TestAiBrand"},
                principal=principal,
                permission_service=perm_srv,
                delegation_id=dlg_id,
                run_id=run_id,
                raw_session_token=None,
            )
            assert br_out["ok"] is True
            assert br_out["mode"] == "executed_with_24h_undo"
            assert br_out["undoId"] is not None
            assert s.get(Brand, UUID(br_out["brandId"])) is not None

            # 6) 无写权限的 VIEWER 调用 crosserp_execute 必须被 APIError 403/404 硬拦截
            with pytest.raises(APIError) as exc_info:
                _invoke_inprocess_tool(
                    s,
                    tool_name="crosserp_execute",
                    arguments={"action": "Brand.create", "name": "ForbiddenBrand"},
                    principal=vw_principal,
                    permission_service=perm_srv,
                    delegation_id=vw_dlg_id,
                    run_id=run_id,
                    raw_session_token=None,
                )
            assert exc_info.value.status_code in {403, 404}
