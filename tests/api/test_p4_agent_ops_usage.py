"""Stage 8A 窗口 4 (`S8A-4` / `P4-01d`) 18 接口全量测试."""

# ruff: noqa: RUF001, RUF003

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.agent.guard import set_ai_mode
from crosserp.audit.log import verify_chain
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentInboxItem,
    AgentSuggestion,
    AgentTaskRecord,
    AuditLog,
    EvalRun,
    ExpenseClaim,
    LlmAlert,
    LlmBudget,
    LlmCall,
    LlmToolCall,
    PromptVersion,
    UserRole,
    Voucher,
    VoucherLine,
)
from crosserp.platform.principal import ActorType, Principal, get_principal


def _app(client: TestClient) -> FastAPI:
    return cast(FastAPI, client.app)


def _setup_user(engine: Any, *, role: str = Role.ADMIN.value) -> UUID:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"p4ops-{uuid4().hex[:10]}",
            password="P4-ops-usage-test-123",
        )
        session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        return user.id


def _use_principal(
    client: TestClient,
    user_id: UUID,
    *,
    roles: frozenset[str] = frozenset({Role.ADMIN.value}),
    agent: bool = False,
) -> Principal:
    principal = Principal(
        user_id=user_id,
        roles=roles,
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id="p4-ops-agent" if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id="p4-ops-run" if agent else None,
    )
    _app(client).dependency_overrides[get_principal] = lambda: principal
    return principal


def test_p4_ops_usage_openapi_metadata(json_client: TestClient) -> None:
    spec = _app(json_client).openapi()["paths"]
    expected = {
        ("/api/v1/agent/tasks", "get"): ("AgentTask", "AgentTask.list", "agent_tool:read", "none"),
        ("/api/v1/agent/tasks", "post"): (
            "AgentTask",
            "AgentTask.create",
            "agent_tool:create",
            "critical",
        ),
        ("/api/v1/agent/tasks/{id}", "get"): (
            "AgentTask",
            "AgentTask.get",
            "agent_tool:read",
            "none",
        ),
        ("/api/v1/agent/tasks/{id}", "patch"): (
            "AgentTask",
            "AgentTask.update",
            "agent_tool:write",
            "critical",
        ),
        ("/api/v1/agent/prompts", "get"): (
            "PromptVersion",
            "PromptVersion.list",
            "agent_tool:read",
            "none",
        ),
        ("/api/v1/agent/prompts", "post"): (
            "PromptVersion",
            "PromptVersion.create",
            "agent_tool:write",
            "critical",
        ),
        ("/api/v1/agent/evals", "get"): ("EvalRun", "EvalRun.list", "agent_tool:read", "none"),
        ("/api/v1/agent/evals", "post"): ("EvalRun", "EvalRun.create", "agent_tool:write", "low"),
        ("/api/v1/agent/evals/{id}/cases", "get"): (
            "EvalRun",
            "EvalRun.read_cases",
            "agent_tool:read",
            "none",
        ),
        ("/api/v1/agent/usage/calls", "get"): (
            "LlmCall",
            "LlmCall.list",
            "agent_tool:read",
            "none",
        ),
        ("/api/v1/agent/usage/calls/{id}", "get"): (
            "LlmCall",
            "LlmCall.get",
            "agent_tool:read",
            "none",
        ),
        ("/api/v1/agent/usage/summary", "get"): (
            "LlmUsage",
            "LlmUsage.list",
            "agent_tool:read",
            "none",
        ),
        ("/api/v1/agent/budgets", "put"): (
            "AgentBudget",
            "AgentBudget.update",
            "agent_tool:write",
            "critical",
        ),
        ("/api/v1/agent/inbox", "get"): (
            "AgentInbox",
            "AgentInbox.list",
            "agent_tool:read",
            "none",
        ),
        ("/api/v1/agent/inbox", "post"): (
            "AgentInbox",
            "AgentInbox.create",
            "agent_tool:read",
            "low",
        ),
        ("/api/v1/agent/alerts", "get"): (
            "AgentAlert",
            "AgentAlert.list",
            "agent_tool:read",
            "none",
        ),
        ("/api/v1/agent/alerts/{id}/ack", "post"): (
            "AgentAlert",
            "AgentAlert.ack",
            "agent_tool:read",
            "low",
        ),
        ("/api/v1/agent/trust", "get"): (
            "AgentTrust",
            "AgentTrust.list",
            "agent_tool:read",
            "none",
        ),
    }
    assert len(expected) == 18
    for (path, method), (entity, action, permission, risk_tier) in expected.items():
        op = spec[path][method]
        meta = op["x-crosserp"]
        assert meta["entity"] == entity
        assert meta["action"] == action
        assert meta["permission"] == permission
        assert meta["riskTier"] == risk_tier


def test_agent_tasks_crud_and_guards(json_client: TestClient) -> None:
    engine = _app(json_client).state.database_engine
    admin_id = _setup_user(engine, role=Role.ADMIN.value)
    admin2_id = _setup_user(engine, role=Role.ADMIN.value)
    viewer_id = _setup_user(engine, role=Role.VIEWER.value)
    finance_id = _setup_user(engine, role=Role.FINANCE.value)

    # 未登录访问返回 401
    unauth = json_client.get("/api/v1/agent/tasks")
    assert unauth.status_code == 401

    # AI 调用 critical 写接口被拒绝
    _use_principal(json_client, admin_id, agent=True)
    ai_create = json_client.post(
        "/api/v1/agent/tasks",
        json={"name": "ai-forbidden-task", "scheduleCron": "0 8 * * *"},
    )
    assert ai_create.status_code == 403
    assert ai_create.json()["code"] == "AI_AUTONOMY_CAPPED"

    # 严格 extra="forbid"：传入未知字段返回 422
    _use_principal(json_client, admin_id, agent=False)
    bad_extra = json_client.post(
        "/api/v1/agent/tasks",
        json={"name": "bad-extra", "schedule": "0 9 * * *"},
    )
    assert bad_extra.status_code == 422

    # 真人创建任务 + 幂等回放 + 同键不同体 409 + 身份隔离
    create_body = {
        "name": "每日对账巡检",
        "taskKind": "scheduled",
        "scheduleCron": "0 9 * * *",
        "delegatorUserId": str(admin_id),
        "delegationScope": ["recon_run:read"],
    }
    resp1 = json_client.post(
        "/api/v1/agent/tasks",
        json=create_body,
        headers={"Idempotency-Key": "task-create-001"},
    )
    assert resp1.status_code == 201
    created = resp1.json()
    task_id = created["id"]
    assert created["name"] == "每日对账巡检"
    assert created["status"] == "active"
    assert created["enabled"] is True
    assert created["version"] == 1
    assert created["auditLogId"]

    resp_replay = json_client.post(
        "/api/v1/agent/tasks",
        json=create_body,
        headers={"Idempotency-Key": "task-create-001"},
    )
    assert resp_replay.status_code == 201
    assert resp_replay.json()["id"] == task_id

    resp_mismatch = json_client.post(
        "/api/v1/agent/tasks",
        json={**create_body, "name": "不同的任务名称"},
        headers={"Idempotency-Key": "task-create-001"},
    )
    assert resp_mismatch.status_code == 409

    # 不同用户使用同一 Idempotency-Key 独立执行，不受他人缓存影响
    _use_principal(json_client, admin2_id, agent=False)
    other_body = {**create_body, "name": "第二个管理员的任务"}
    resp_other = json_client.post(
        "/api/v1/agent/tasks",
        json=other_body,
        headers={"Idempotency-Key": "task-create-001"},
    )
    assert resp_other.status_code == 201
    assert resp_other.json()["id"] != task_id
    assert resp_other.json()["name"] == "第二个管理员的任务"

    # viewer 可读不可写，写接口无权返回 404
    _use_principal(json_client, viewer_id, roles=frozenset({Role.VIEWER.value}), agent=False)
    assert json_client.get("/api/v1/agent/tasks").status_code == 200
    assert json_client.get(f"/api/v1/agent/tasks/{task_id}").status_code == 200
    assert (
        json_client.post("/api/v1/agent/tasks", json={"name": "viewer-denied"}).status_code == 404
    )
    assert (
        json_client.patch(f"/api/v1/agent/tasks/{task_id}", json={"enabled": False}).status_code
        == 404
    )
    assert (
        json_client.post(
            "/api/v1/agent/prompts", json={"name": "viewer-denied", "content": "x"}
        ).status_code
        == 404
    )
    assert (
        json_client.post("/api/v1/agent/evals", json={"model": "viewer-denied"}).status_code == 404
    )
    assert (
        json_client.put(
            "/api/v1/agent/budgets", json={"limitAmount": "10.00", "currency": "CNY"}
        ).status_code
        == 404
    )

    # 无 agent_tool:read 权限的角色访问读写接口均返回 404
    _use_principal(json_client, finance_id, roles=frozenset({Role.FINANCE.value}), agent=False)
    assert json_client.get("/api/v1/agent/tasks").status_code == 404
    assert json_client.post("/api/v1/agent/inbox", json={"fileName": "x.json"}).status_code == 404
    assert json_client.post(f"/api/v1/agent/alerts/{uuid4()}/ack", json={}).status_code == 404

    # 真人 admin 修改与乐观锁冲突
    _use_principal(json_client, admin_id, agent=False)
    patch_resp = json_client.patch(
        f"/api/v1/agent/tasks/{task_id}",
        json={"enabled": False, "expectedVersion": 1},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["enabled"] is False
    assert patch_resp.json()["status"] == "paused"
    assert patch_resp.json()["version"] == 2

    conflict_resp = json_client.patch(
        f"/api/v1/agent/tasks/{task_id}",
        json={"enabled": True, "expectedVersion": 1},
    )
    assert conflict_resp.status_code == 409

    # AI 不能调用 PATCH /agent/tasks/{id}
    _use_principal(json_client, admin_id, agent=True)
    ai_patch = json_client.patch(f"/api/v1/agent/tasks/{task_id}", json={"enabled": True})
    assert ai_patch.status_code == 403

    with Session(engine) as session:
        count = session.scalar(select(func.count()).select_from(AgentTaskRecord))
        assert count == 2
        assert verify_chain(session).ok


def test_prompts_and_evals_workflow(json_client: TestClient) -> None:
    engine = _app(json_client).state.database_engine
    admin_id = _setup_user(engine, role=Role.ADMIN.value)

    _use_principal(json_client, admin_id, agent=False)
    prompt_text = "你是 CrossERP 财务助手，只能基于只读工具结果回答。"
    p1 = json_client.post(
        "/api/v1/agent/prompts",
        json={"name": "finance-qa", "content": prompt_text},
    )
    assert p1.status_code == 201
    p1_data = p1.json()
    expected_sha = hashlib.sha256(prompt_text.encode()).hexdigest()
    assert p1_data["sha256"] == expected_sha
    assert p1_data["version"] == "v1"

    # 严格 extra="forbid"：不支持未声明字段 body
    p_bad_extra = json_client.post(
        "/api/v1/agent/prompts",
        json={"name": "finance-qa", "body": prompt_text},
    )
    assert p_bad_extra.status_code == 422

    # 同名同 sha256 返回 409
    p_dup = json_client.post(
        "/api/v1/agent/prompts",
        json={"name": "finance-qa", "content": prompt_text},
    )
    assert p_dup.status_code == 409

    # 同名不同内容生成新版本
    p2 = json_client.post(
        "/api/v1/agent/prompts",
        json={"name": "finance-qa", "content": prompt_text + "\n补充约束。"},
    )
    assert p2.status_code == 201
    assert p2.json()["version"] == "v2"

    # 列表过滤
    plist = json_client.get("/api/v1/agent/prompts", params={"q": "finance-qa"})
    assert plist.status_code == 200
    assert plist.json()["total"] == 2

    # 自定义评测缺少必要 input 字段时显式返回 422
    bad_custom_eval = json_client.post(
        "/api/v1/agent/evals",
        json={
            "model": "custom-bad",
            "cases": [
                {
                    "caseId": "c1",
                    "name": "missing-text",
                    "kind": "verify_numbers",
                    "input": {},
                    "expectedOk": True,
                }
            ],
        },
    )
    assert bad_custom_eval.status_code == 422

    # AI 调用 critical 的 POST /agent/prompts 被拦截
    _use_principal(json_client, admin_id, agent=True)
    assert (
        json_client.post("/api/v1/agent/prompts", json={"name": "x", "content": "y"}).status_code
        == 403
    )

    # AI 在 normal 模式下允许发起 low 风险离线评测
    eval_resp = json_client.post(
        "/api/v1/agent/evals",
        json={"model": "offline-smoke", "promptVersionId": p1_data["id"]},
    )
    assert eval_resp.status_code == 201
    eval_data = eval_resp.json()
    assert eval_data["total"] == 5
    assert eval_data["passed"] == 5
    assert eval_data["passRateBps"] == 10000
    assert eval_data["passRatePercent"] == "100.00%"

    # 查询 eval 列表与 cases 分页
    eval_list = json_client.get("/api/v1/agent/evals")
    assert eval_list.status_code == 200
    assert eval_list.json()["total"] == 1

    cases_page1 = json_client.get(
        f"/api/v1/agent/evals/{eval_data['id']}/cases",
        params={"page": 1, "pageSize": 2},
    )
    assert cases_page1.status_code == 200
    assert len(cases_page1.json()["items"]) == 2
    assert cases_page1.json()["total"] == 5

    # AI 模式关闭后，low 风险写动作也被拦截
    with Session(engine) as session, session.begin():
        set_ai_mode(session, "off", updated_by=admin_id)
    eval_off = json_client.post("/api/v1/agent/evals", json={"model": "offline-smoke"})
    assert eval_off.status_code == 409
    assert eval_off.json()["code"] == "AI_MODE_OFF"


def test_usage_calls_sensitive_read_audit_and_budget_alerts(json_client: TestClient) -> None:
    engine = _app(json_client).state.database_engine
    admin_id = _setup_user(engine, role=Role.ADMIN.value)
    now = datetime.now(UTC)
    current_period = now.strftime("%Y-%m")

    with Session(engine) as session, session.begin():
        pv = PromptVersion(
            id=uuid4(),
            name="usage-test-prompt",
            version="v1",
            sha256="a" * 64,
            content="prompt",
            created_at=now,
        )
        session.add(pv)
        session.flush()

        call1_id = uuid4()
        call2_id = uuid4()
        session.add_all(
            [
                LlmCall(
                    id=call1_id,
                    ts=now,
                    user_id=admin_id,
                    username="admin",
                    channel="web",
                    model="gpt-4o-mini",
                    prompt_version_id=pv.id,
                    input_tokens=1200,
                    output_tokens=300,
                    latency_ms=150,
                    cost_estimate=Decimal("12.3456"),
                    currency="CNY",
                    status="ok",
                    refusal_reason=None,
                    question_text=(
                        "敏感问题正文: 请问店铺 A 秘密客户 alice@example.com 的毛利是多少?"
                    ),
                    answer_text="敏感回答正文：毛利 100.00 元。",
                    trace_id="trace-1",
                    request_id="req-1",
                ),
                LlmCall(
                    id=call2_id,
                    ts=now,
                    user_id=admin_id,
                    username="admin",
                    channel="mcp",
                    model="gpt-4o-mini",
                    prompt_version_id=pv.id,
                    input_tokens=800,
                    output_tokens=200,
                    latency_ms=120,
                    cost_estimate=Decimal("30.0000"),
                    currency="CNY",
                    status="ok",
                    refusal_reason=None,
                    question_text="敏感问题2",
                    answer_text="敏感回答2",
                    trace_id="trace-2",
                    request_id="req-2",
                ),
            ]
        )
        session.add(
            LlmToolCall(
                id=uuid4(),
                llm_call_id=call1_id,
                seq=1,
                tool_name="get_profit",
                args_json={"store": "US-1", "api_key": "sk-secret-value"},
                result_rows=3,
                latency_ms=20,
                status="ok",
            )
        )

    _use_principal(json_client, admin_id, agent=False)

    # 1. 列表接口严格脱敏，不返回敏感正文
    calls_resp = json_client.get("/api/v1/agent/usage/calls")
    assert calls_resp.status_code == 200
    calls_data = calls_resp.json()
    assert calls_data["total"] == 2
    for item in calls_data["items"]:
        assert "questionText" not in item
        assert "answerText" not in item
        assert item["redacted"] is True

    # 2. 单条详情敏感读：返回正文 + 工具参数脱敏 + 写入审计日志
    with Session(engine) as session:
        audit_before = session.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == "LlmCall.get")
        )
        assert audit_before == 0

    detail_resp = json_client.get(f"/api/v1/agent/usage/calls/{call1_id}")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["questionText"].startswith("敏感问题正文")
    assert detail["answerText"].startswith("敏感回答正文")
    assert detail["costEstimate"] == "12.3456"
    assert detail["toolCalls"][0]["args"]["api_key"] == "***"
    assert detail["auditLogId"]

    with Session(engine) as session:
        audit_row = session.scalar(select(AuditLog).where(AuditLog.action == "LlmCall.get"))
        assert audit_row is not None
        assert audit_row.target_type == "LlmCall"
        assert verify_chain(session).ok

    # 不存在记录返回 404
    assert json_client.get(f"/api/v1/agent/usage/calls/{uuid4()}").status_code == 404

    # 3. PUT /agent/budgets 禁止 float，支持字符串金额 Decimal 解析，超限触发 LlmAlert
    bad_float = json_client.put(
        "/api/v1/agent/budgets",
        json={"period": current_period, "limitAmount": 40.5, "currency": "CNY"},
    )
    assert bad_float.status_code == 422

    budget_resp = json_client.put(
        "/api/v1/agent/budgets",
        json={
            "scope": "global",
            "period": current_period,
            "limitAmount": "40.0000",
            "limitTokens": 2000,
            "currency": "CNY",
            "warnPercent": 80,
        },
    )
    assert budget_resp.status_code == 200
    budget_data = budget_resp.json()
    assert budget_data["limitAmount"] == "40.0000"
    assert budget_data["usedAmount"] == "42.3456"
    assert budget_data["usedTokens"] == 2500
    assert len(budget_data["triggeredAlerts"]) == 2
    kinds = {a["kind"] for a in budget_data["triggeredAlerts"]}
    assert kinds == {"amount_exceeded", "tokens_exceeded"}

    # 4. GET /agent/usage/summary 用 Decimal/万分位整数汇总
    summary_resp = json_client.get("/api/v1/agent/usage/summary", params={"period": current_period})
    assert summary_resp.status_code == 200
    summary = summary_resp.json()
    assert summary["callCount"] == 2
    assert summary["inputTokens"] == 2000
    assert summary["outputTokens"] == 500
    assert summary["totalTokens"] == 2500
    assert summary["totalCost"] == "42.3456"
    assert summary["totalCostMinor"] == 423456
    assert summary["budgetLimitAmount"] == "40.0000"
    assert summary["budgetLimitTokens"] == 2000
    assert summary["usagePercent"] == "105.86"
    assert summary["unackedAlertCount"] == 2

    # 5. GET /agent/alerts 与 POST /agent/alerts/{id}/ack
    alerts_resp = json_client.get("/api/v1/agent/alerts", params={"q": "open"})
    assert alerts_resp.status_code == 200
    assert alerts_resp.json()["total"] == 2
    alert_id = alerts_resp.json()["items"][0]["id"]

    ack_resp = json_client.post(
        f"/api/v1/agent/alerts/{alert_id}/ack",
        json={"comment": "已核实本月促销导致调用增长"},
    )
    assert ack_resp.status_code == 200
    ack_data = ack_resp.json()
    assert ack_data["status"] == "acked"
    assert ack_data["acknowledgedBy"] == str(admin_id)
    assert ack_data["acknowledgedAt"] is not None

    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(LlmBudget)) == 1
        alert_row = session.get(LlmAlert, UUID(alert_id))
        assert alert_row is not None
        assert alert_row.acknowledged_by == admin_id


def test_inbox_draft_only_no_ledger_write_and_trust_metrics(json_client: TestClient) -> None:
    engine = _app(json_client).state.database_engine
    admin_id = _setup_user(engine, role=Role.ADMIN.value)
    _use_principal(json_client, admin_id, agent=False)

    # 1. JSON 提交票据收件箱草稿（OpenAPI 规定响应码 200）
    json_inbox = json_client.post(
        "/api/v1/agent/inbox",
        json={
            "fileName": "dhl_freight_202611.json",
            "docKind": "freight_bill",
            "vendor": "DHL Express",
            "invoiceNo": "INV-20261128",
            "issueDate": "2026-11-28",
            "currency": "USD",
            "amount": "1,234.50",
        },
        headers={"Idempotency-Key": "inbox-json-001"},
    )
    assert json_inbox.status_code == 200
    item1 = json_inbox.json()
    assert item1["status"] == "classified"
    assert item1["draftOnly"] is True
    assert item1["extracted"]["amount"] == "1234.5000"
    assert item1["extracted"]["amountMinor"] == 12345000
    assert item1["extracted"]["currency"] == "USD"
    assert item1["extracted"]["invoiceNo"] == "INV-20261128"

    # 同 Idempotency-Key 不同体返回 409
    inbox_conflict = json_client.post(
        "/api/v1/agent/inbox",
        json={
            "fileName": "other.json",
            "docKind": "invoice",
            "currency": "USD",
            "amount": "99.00",
        },
        headers={"Idempotency-Key": "inbox-json-001"},
    )
    assert inbox_conflict.status_code == 409

    # 2. multipart 文件上传提交票据收件箱草稿（响应码 200）
    receipt_bytes = (
        "发票号: INV-889900\n日期: 2026-11-27\n金额: CNY 560.25\n商家: 办公用品采购"
    ).encode()
    upload_inbox = json_client.post(
        "/api/v1/agent/inbox",
        files={"file": ("office_receipt.txt", receipt_bytes, "text/plain")},
        data={"meta": '{"vendor":"办公用品店","docKind":"receipt"}'},
    )
    assert upload_inbox.status_code == 200
    item2 = upload_inbox.json()
    assert item2["fileId"] is not None
    assert item2["docKind"] == "receipt"
    assert item2["extracted"]["amount"] == "560.2500"
    assert item2["extracted"]["amountMinor"] == 5602500
    assert item2["extracted"]["suggestedAction"] == "ExpenseClaim.create"

    # 确认 inbox 仅生成草稿，未直接写入财务凭证或报销正式表
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(AgentInboxItem)) == 2
        assert session.scalar(select(func.count()).select_from(Voucher)) == 0
        assert session.scalar(select(func.count()).select_from(VoucherLine)) == 0
        assert session.scalar(select(func.count()).select_from(ExpenseClaim)) == 0

    inbox_list = json_client.get("/api/v1/agent/inbox", params={"q": "office_receipt"})
    assert inbox_list.status_code == 200
    assert inbox_list.json()["total"] == 1

    # 3. 可信度看板（基于 AgentSuggestion 与 EvalRun 的 bps 计算）
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add_all(
            [
                AgentSuggestion(
                    id=uuid4(),
                    kind="recon.match",
                    status="executed",
                    on_behalf_of=admin_id,
                    created_at=now,
                    updated_at=now,
                ),
                AgentSuggestion(
                    id=uuid4(),
                    kind="recon.match",
                    status="undone",
                    on_behalf_of=admin_id,
                    created_at=now,
                    updated_at=now,
                ),
                AgentSuggestion(
                    id=uuid4(),
                    kind="recon.match",
                    status="approved",
                    on_behalf_of=admin_id,
                    created_at=now,
                    updated_at=now,
                ),
                AgentSuggestion(
                    id=uuid4(),
                    kind="expense.draft",
                    status="dismissed",
                    on_behalf_of=admin_id,
                    created_at=now,
                    updated_at=now,
                ),
                EvalRun(
                    id=uuid4(),
                    ts=now,
                    model="offline-eval",
                    prompt_version_id=None,
                    git_sha="cf801fb",
                    total=10,
                    passed=8,
                    details_json={"status": "finished", "cases": []},
                    triggered_by=str(admin_id),
                ),
            ]
        )

    trust_resp = json_client.get("/api/v1/agent/trust")
    assert trust_resp.status_code == 200
    trust = trust_resp.json()
    assert trust["totalSuggestions"] == 4
    assert trust["adoptedCount"] == 3
    assert trust["executedOrUndoneCount"] == 2
    assert trust["undoneCount"] == 1
    assert trust["adoptionRateBps"] == 7500
    assert trust["adoptionRatePercent"] == "75.00%"
    assert trust["undoRateBps"] == 5000
    assert trust["undoRatePercent"] == "50.00%"
    assert trust["evalTotalCases"] == 10
    assert trust["evalPassedCases"] == 8
    assert trust["evalPassRateBps"] == 8000
    assert trust["evalPassRatePercent"] == "80.00%"
    assert len(trust["byKind"]) == 2
