"""P4-01c 智能体会话、SSE 流式问答、运行步骤与建议闭环 13 接口集成测试。"""

# ruff: noqa: RUF001, RUF003

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.agent.crypto import DEFAULT_MODEL_CONFIG_AAD, SecretKeyRing
from crosserp.agent.guard import set_ai_mode
from crosserp.db.repo.users import create_user, grant_role
from crosserp.db.schema import (
    AgentCheckpoint,
    AgentMessage,
    AgentRunStep,
    AgentSuggestion,
    Approval,
    Delegation,
    IamPermissionOverride,
    LlmCall,
    LlmToolCall,
    ModelConfigRecord,
    Voucher,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from tests.agent.fake_openai_sse import FakeOpenAISSE


def _seed_user(client: TestClient, role: str, *, username_prefix: str = "p4c") -> Principal:
    engine = client.app.state.database_engine
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"{username_prefix}-{uuid4().hex[:10]}",
            password="P4c-test-password-123!",
            roles=(),
        )
        grant_role(session, user.id, role)
        return Principal(user_id=user.id, roles=frozenset({role}))


def _seed_agent_operator(client: TestClient, *, username_prefix: str = "op") -> Principal:
    engine = client.app.state.database_engine
    perms = (
        "system:read",
        "agent_tool:read",
        "agent_suggestion:read",
        "agent_suggestion:create",
    )
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"{username_prefix}-{uuid4().hex[:10]}",
            password="P4c-test-password-123!",
            roles=(),
        )
        grant_role(session, user.id, "operator")
        session.add_all(
            IamPermissionOverride(
                user_id=user.id,
                permission=perm,
                effect="allow",
                reason="p4c test agent operator",
                data_scopes=[],
                created_at=now,
            )
            for perm in perms
        )
        return Principal(user_id=user.id, roles=frozenset({"operator"}))


def _as_agent(principal: Principal, *, agent_id: str = "p4c-agent") -> Principal:
    return Principal(
        user_id=principal.user_id,
        roles=principal.roles,
        actor_type=ActorType.AGENT,
        agent_id=agent_id,
        on_behalf_of=principal.user_id,
        channel="mcp",
    )


def _install_model_config(client: TestClient, *, base_url: str, model: str = "fake-gpt-4o") -> None:
    engine = client.app.state.database_engine
    _, ciphertext = SecretKeyRing.from_env().encrypt(
        "sk-fake-p4c-secret", aad=DEFAULT_MODEL_CONFIG_AAD
    )
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        existing = session.scalar(
            select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default")
        )
        if existing is None:
            session.add(
                ModelConfigRecord(
                    id=uuid4(),
                    config_key="default",
                    base_url=base_url,
                    model=model,
                    api_key_ciphertext=ciphertext,
                    masked_api_key="sk-f****cret",
                    key_version="v1",
                    temperature_text="0.1",
                    max_tokens=1024,
                    revision=1,
                    last_test_at=now,
                    last_test_ok=True,
                    updated_by=None,
                    updated_at=now,
                )
            )
        else:
            existing.base_url = base_url
            existing.model = model
            existing.api_key_ciphertext = ciphertext
            existing.updated_at = now


def _parse_sse(raw_text: str) -> list[tuple[str, dict[str, object]]]:
    events: list[tuple[str, dict[str, object]]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = ""
        data_line = ""
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_line = line[5:].strip()
        if event_name and data_line:
            events.append((event_name, json.loads(data_line)))
    return events


def test_unauthenticated_requests_rejected(json_client: TestClient) -> None:
    fake_id = str(uuid4())
    assert json_client.get("/api/v1/agent/threads").status_code == 401
    assert json_client.post("/api/v1/agent/threads", json={}).status_code == 401
    assert json_client.get(f"/api/v1/agent/threads/{fake_id}/messages").status_code == 401
    assert (
        json_client.post(
            f"/api/v1/agent/threads/{fake_id}/messages",
            json={"content": "hi", "initiator": {"userId": fake_id, "role": "admin"}},
        ).status_code
        == 401
    )
    assert json_client.get("/api/v1/agent/runs").status_code == 401
    assert (
        json_client.post(
            "/api/v1/agent/runs",
            json={"question": "hi", "initiator": {"userId": fake_id, "role": "admin"}},
        ).status_code
        == 401
    )
    assert json_client.get(f"/api/v1/agent/runs/{fake_id}").status_code == 401
    assert json_client.get(f"/api/v1/agent/runs/{fake_id}/steps").status_code == 401
    assert (
        json_client.post(f"/api/v1/agent/runs/{fake_id}/suggestion-step", json={}).status_code
        == 401
    )
    assert json_client.post(f"/api/v1/agent/runs/{fake_id}/cancel", json={}).status_code == 401
    assert json_client.get("/api/v1/agent/suggestions").status_code == 401
    assert (
        json_client.post(
            "/api/v1/agent/suggestions",
            json={"kind": "voucher.draft", "module": "gl"},
        ).status_code
        == 401
    )
    assert (
        json_client.post(f"/api/v1/agent/suggestions/{fake_id}/dismiss", json={}).status_code == 401
    )


def test_sse_stream_two_round_tool_calls_and_thread_flow(json_client: TestClient) -> None:
    admin_a = _seed_user(json_client, "admin", username_prefix="usera")
    json_client.app.dependency_overrides[get_principal] = lambda: admin_a

    with FakeOpenAISSE(
        reply_text="已完成对账排查：全部 12 笔结算记录已核对完毕。",
        tool_call_name="crosserp_describe",
        tool_call_args={"entity": "AgentSuggestion"},
    ) as fake_llm:
        _install_model_config(json_client, base_url=fake_llm.base_url, model="fake-sse-v1")

        # 1. 新建会话 (201)
        create_resp = json_client.post(
            "/api/v1/agent/threads",
            json={"title": "SSE 两轮工具测试", "pageContext": {"page": "G01"}},
            headers={"Idempotency-Key": "thread-create-1"},
        )
        assert create_resp.status_code == 201
        thread_id = create_resp.json()["id"]

        # 幂等重放返回同一 thread_id
        replay_resp = json_client.post(
            "/api/v1/agent/threads",
            json={"title": "SSE 两轮工具测试", "pageContext": {"page": "G01"}},
            headers={"Idempotency-Key": "thread-create-1"},
        )
        assert replay_resp.status_code == 201
        assert replay_resp.json()["id"] == thread_id

        # 2. SSE 流式问答 (Accept: text/event-stream)
        sse_resp = json_client.post(
            f"/api/v1/agent/threads/{thread_id}/messages",
            json={
                "content": "帮我检查 AgentSuggestion 实体结构并汇总对账",
                "initiator": {"userId": str(admin_a.user_id), "role": "admin"},
                "stream": True,
            },
            headers={"Accept": "text/event-stream"},
        )
        assert sse_resp.status_code == 200
        assert "text/event-stream" in sse_resp.headers["content-type"]

        # 断言 FakeOpenAISSE 经历了两轮请求：round 1 返回 tool_calls，round 2 携带 tool 结果收口
        assert len(fake_llm.received_requests) == 2
        second_messages = fake_llm.received_requests[1]["messages"]
        assert any(msg.get("role") == "tool" for msg in second_messages)

        events = _parse_sse(sse_resp.text)
        delta_events = [item for item in events if item[0] == "delta"]
        done_events = [item for item in events if item[0] == "done"]
        assert len(delta_events) >= 2
        assert len(done_events) == 1
        done_payload = done_events[0][1]
        assert done_payload["answer"] == "已完成对账排查：全部 12 笔结算记录已核对完毕。"
        assert done_payload["model"] == "fake-sse-v1"
        assert done_payload["threadId"] == thread_id
        assert len(done_payload["steps"]) == 1
        assert done_payload["steps"][0]["toolName"] == "crosserp_describe"
        run_id = done_payload["runId"]
        delegation_id = done_payload["delegationId"]

        # 3. JSON 默认问答模式
        json_resp = json_client.post(
            f"/api/v1/agent/threads/{thread_id}/messages",
            json={
                "content": "再查一次",
                "initiator": {"userId": str(admin_a.user_id), "role": "admin"},
                "stream": False,
            },
        )
        assert json_resp.status_code == 200
        j_body = json_resp.json()
        assert j_body["runId"]
        assert j_body["delegationId"] == delegation_id  # 同一会话静默续期复用通行证
        assert j_body["messageId"]
        assert j_body["answer"] == "已完成对账排查：全部 12 笔结算记录已核对完毕。"

    # 4. 读取会话列表、消息、运行详情与运行步骤
    threads_resp = json_client.get("/api/v1/agent/threads")
    assert threads_resp.status_code == 200
    assert threads_resp.json()["total"] == 1

    msgs_resp = json_client.get(f"/api/v1/agent/threads/{thread_id}/messages")
    assert msgs_resp.status_code == 200
    assert msgs_resp.json()["total"] == 4

    run_detail = json_client.get(f"/api/v1/agent/runs/{run_id}")
    assert run_detail.status_code == 200
    assert run_detail.json()["status"] == "finished"

    steps_resp = json_client.get(f"/api/v1/agent/runs/{run_id}/steps")
    assert steps_resp.status_code == 200
    assert steps_resp.json()["total"] == 1
    assert steps_resp.json()["items"][0]["toolName"] == "crosserp_describe"

    # 5. 验证数据库落库完整：Delegation / AgentRunStep / AgentCheckpoint / LlmCall / LlmToolCall
    with Session(json_client.app.state.database_engine) as session:
        deleg = session.get(Delegation, UUID(str(delegation_id)))
        assert deleg is not None and deleg.status == "active"
        cp_count = session.scalar(
            select(func.count(AgentCheckpoint.id)).where(
                AgentCheckpoint.thread_id == UUID(thread_id)
            )
        )
        assert cp_count == 1
        cp_row = session.scalar(
            select(AgentCheckpoint).where(AgentCheckpoint.thread_id == UUID(thread_id))
        )
        assert cp_row is not None and cp_row.expected_version == 2
        llm_count = session.scalar(select(func.count(LlmCall.id)))
        tool_count = session.scalar(select(func.count(LlmToolCall.id)))
        msg_count = session.scalar(
            select(func.count(AgentMessage.id)).where(AgentMessage.thread_id == UUID(thread_id))
        )
        step_count = session.scalar(
            select(func.count(AgentRunStep.id)).where(AgentRunStep.run_id == UUID(str(run_id)))
        )
        assert llm_count == 2 and tool_count == 2
        assert msg_count == 4 and step_count == 1


def test_cross_user_isolation_and_admin_runs_visibility(json_client: TestClient) -> None:
    user_a = _seed_agent_operator(json_client, username_prefix="opa")
    user_b = _seed_agent_operator(json_client, username_prefix="opb")
    viewer_user = _seed_user(json_client, "viewer", username_prefix="view")
    admin_user = _seed_user(json_client, "admin", username_prefix="admall")

    # 缺权限用户被 404 拦截
    json_client.app.dependency_overrides[get_principal] = lambda: viewer_user
    assert json_client.post("/api/v1/agent/threads", json={}).status_code == 404
    assert (
        json_client.post(
            "/api/v1/agent/suggestions", json={"kind": "voucher.draft", "module": "gl"}
        ).status_code
        == 404
    )

    json_client.app.dependency_overrides[get_principal] = lambda: user_a
    t_resp = json_client.post("/api/v1/agent/threads", json={"title": "A的私密会话"})
    assert t_resp.status_code == 201
    thread_a_id = t_resp.json()["id"]

    run_resp = json_client.post(
        "/api/v1/agent/runs",
        json={
            "threadId": thread_a_id,
            "question": "查看我的店铺订单",
            "initiator": {"userId": str(user_a.user_id), "role": "operator"},
        },
    )
    assert run_resp.status_code == 200
    run_a_id = run_resp.json()["runId"]

    sug_resp = json_client.post(
        "/api/v1/agent/suggestions",
        json={"agentRunId": run_a_id, "kind": "order.check", "module": "sales"},
    )
    assert sug_resp.status_code == 201
    sug_a_id = sug_resp.json()["id"]

    # 用户 B 跨人访问全部 404 或空列表
    json_client.app.dependency_overrides[get_principal] = lambda: user_b
    assert json_client.get("/api/v1/agent/threads").json()["total"] == 0
    assert json_client.get(f"/api/v1/agent/threads/{thread_a_id}/messages").status_code == 404
    assert (
        json_client.post(
            f"/api/v1/agent/threads/{thread_a_id}/messages",
            json={
                "content": "越权提问",
                "initiator": {"userId": str(user_b.user_id), "role": "operator"},
            },
        ).status_code
        == 404
    )
    assert json_client.get("/api/v1/agent/runs").json()["total"] == 0
    assert json_client.get(f"/api/v1/agent/runs/{run_a_id}").status_code == 404
    assert json_client.get(f"/api/v1/agent/runs/{run_a_id}/steps").status_code == 404
    assert (
        json_client.post(f"/api/v1/agent/runs/{run_a_id}/suggestion-step", json={}).status_code
        == 404
    )
    assert json_client.post(f"/api/v1/agent/runs/{run_a_id}/cancel", json={}).status_code == 404
    assert json_client.get("/api/v1/agent/suggestions").json()["total"] == 0
    assert (
        json_client.post(f"/api/v1/agent/suggestions/{sug_a_id}/dismiss", json={}).status_code
        == 404
    )

    # 管理员具 audit_log:read 可见全部 runs 和 suggestions，但 threads 依然严格只看本人
    json_client.app.dependency_overrides[get_principal] = lambda: admin_user
    assert json_client.get("/api/v1/agent/threads").json()["total"] == 0
    assert json_client.get(f"/api/v1/agent/runs?userId={user_a.user_id}").json()["total"] == 1
    assert json_client.get(f"/api/v1/agent/runs/{run_a_id}").status_code == 200
    assert json_client.get("/api/v1/agent/suggestions").json()["total"] == 1


def test_initiator_mismatch_and_ai_mode_off(json_client: TestClient) -> None:
    admin_user = _seed_user(json_client, "admin", username_prefix="guard")
    other_id = str(uuid4())
    json_client.app.dependency_overrides[get_principal] = lambda: admin_user

    thread_id = json_client.post("/api/v1/agent/threads", json={}).json()["id"]

    # 1. initiator.userId 不一致 -> 409 AI_INITIATOR_MISMATCH
    mismatch_msg = json_client.post(
        f"/api/v1/agent/threads/{thread_id}/messages",
        json={
            "content": "hi",
            "initiator": {"userId": other_id, "role": "admin"},
        },
    )
    assert mismatch_msg.status_code == 409
    assert mismatch_msg.json()["code"] == "AI_INITIATOR_MISMATCH"

    mismatch_run = json_client.post(
        "/api/v1/agent/runs",
        json={
            "question": "hi",
            "initiator": {"userId": other_id, "role": "admin"},
        },
    )
    assert mismatch_run.status_code == 409
    assert mismatch_run.json()["code"] == "AI_INITIATOR_MISMATCH"

    # 2. 关闭 AI 模式 -> 409 AI_MODE_OFF
    with Session(json_client.app.state.database_engine) as session, session.begin():
        set_ai_mode(session, "off", updated_by=admin_user.user_id)

    off_msg = json_client.post(
        f"/api/v1/agent/threads/{thread_id}/messages",
        json={
            "content": "hi",
            "initiator": {"userId": str(admin_user.user_id), "role": "admin"},
        },
    )
    assert off_msg.status_code == 409
    assert off_msg.json()["code"] == "AI_MODE_OFF"

    off_run = json_client.post(
        "/api/v1/agent/runs",
        json={
            "question": "hi",
            "initiator": {"userId": str(admin_user.user_id), "role": "admin"},
        },
    )
    assert off_run.status_code == 409
    assert off_run.json()["code"] == "AI_MODE_OFF"


def test_suggestion_step_create_approval_undo_and_daily_summary(json_client: TestClient) -> None:
    admin_user = _seed_user(json_client, "admin", username_prefix="sug")
    agent_admin = _as_agent(admin_user)
    json_client.app.dependency_overrides[get_principal] = lambda: agent_admin

    # 1. Agent 发起独立运行（不传 threadId 自动创建线程并写入 Checkpoint）
    run_resp = json_client.post(
        "/api/v1/agent/runs",
        json={
            "question": "生成本月费用调账建议",
            "initiator": {"userId": str(admin_user.user_id), "role": "admin"},
        },
    )
    assert run_resp.status_code == 200
    run_id = run_resp.json()["runId"]

    # 2. 中风险建议步骤 -> 自动生成 AgentSuggestion + 24h Undo + 每日摘要
    step_resp = json_client.post(
        f"/api/v1/agent/runs/{run_id}/suggestion-step",
        json={
            "kind": "voucher.draft",
            "module": "gl",
            "autonomyLevel": "L3",
            "confidence": "high",
            "payload": {"amountMinor": 100000, "currency": "CNY"},
            "evidence": [{"table": "settlement", "rowId": "s-1", "field": "net", "value": 100000}],
        },
    )
    assert step_resp.status_code == 200
    step_body = step_resp.json()
    step_sug_id = step_body["suggestionId"]
    step_undo_id = step_body["undoId"]
    assert step_body["reverseAction"] == "AgentRun.revert_suggestion_step"

    # 3. 中风险提交建议 (201) -> 生成 origin=agent 建议并进审批中心（绝不写正式账务主表）
    sug_resp = json_client.post(
        "/api/v1/agent/suggestions",
        json={
            "agentRunId": run_id,
            "kind": "voucher.draft",
            "module": "gl",
            "autonomyLevel": "L3",
            "confidence": "high",
            "payload": {"memo": "agent draft voucher", "amountMinor": 50000},
            "evidence": [{"table": "recon_issue", "rowId": "ri-1"}],
        },
    )
    assert sug_resp.status_code == 201
    sug_body = sug_resp.json()
    assert sug_body["status"] == "submitted"
    assert sug_body["origin"] == "agent"
    assert sug_body["approvalId"]
    sug_id = sug_body["id"]
    sug_undo_id = sug_body["undoId"]

    # 确认生成了 Approval 且未直接写入正式凭证表 Voucher
    with Session(json_client.app.state.database_engine) as session:
        approval_row = session.get(Approval, UUID(str(sug_body["approvalId"])))
        assert approval_row is not None
        assert approval_row.target_type == "AgentSuggestion"
        assert approval_row.actor_type == "agent"
        assert session.scalar(select(func.count(Voucher.id))) == 0

    # 4. 每日摘要联动可见以上 2 条中风险记录
    summary_resp = json_client.get("/api/v1/agent/daily-summary")
    assert summary_resp.status_code == 200
    summary_actions = {item["action"] for item in summary_resp.json()["items"]}
    assert "AgentRun.suggestion_step" in summary_actions
    assert "AgentSuggestion.create" in summary_actions

    # 5. Agent 调用 Critical 档取消/忽略/撤销必须被拦截 403 AI_AUTONOMY_CAPPED
    assert json_client.post(f"/api/v1/agent/runs/{run_id}/cancel", json={}).status_code == 403
    assert (
        json_client.post(f"/api/v1/agent/suggestions/{sug_id}/dismiss", json={}).status_code == 403
    )
    assert json_client.post(f"/api/v1/agent/suggestions/{sug_undo_id}/undo").status_code == 403

    # 6. 切回真人：执行 24h 撤销两条中风险动作并验证状态变更为 undone
    json_client.app.dependency_overrides[get_principal] = lambda: admin_user
    undo_step = json_client.post(f"/api/v1/agent/suggestions/{step_undo_id}/undo")
    assert undo_step.status_code == 200
    assert undo_step.json()["undone"] is True

    undo_sug = json_client.post(f"/api/v1/agent/suggestions/{sug_undo_id}/undo")
    assert undo_sug.status_code == 200
    assert undo_sug.json()["undone"] is True

    with Session(json_client.app.state.database_engine) as session:
        s1 = session.get(AgentSuggestion, UUID(step_sug_id))
        s2 = session.get(AgentSuggestion, UUID(sug_id))
        assert s1 is not None and s1.status == "undone"
        assert s2 is not None and s2.status == "undone"


def test_human_cancel_run_and_dismiss_suggestion(json_client: TestClient) -> None:
    admin_user = _seed_user(json_client, "admin", username_prefix="hum")
    json_client.app.dependency_overrides[get_principal] = lambda: admin_user

    run_resp = json_client.post(
        "/api/v1/agent/runs",
        json={
            "question": "执行长任务",
            "initiator": {"userId": str(admin_user.user_id), "role": "admin"},
        },
    )
    assert run_resp.status_code == 200
    run_id = run_resp.json()["runId"]
    delegation_id = run_resp.json()["delegationId"]

    # 真人取消运行并撤销关联委托
    cancel_resp = json_client.post(
        f"/api/v1/agent/runs/{run_id}/cancel",
        json={"reason": "用户主动停止"},
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"
    assert cancel_resp.json()["revokedDelegations"] >= 1

    with Session(json_client.app.state.database_engine) as session:
        deleg = session.get(Delegation, UUID(delegation_id))
        assert deleg is not None and deleg.status == "revoked"
        assert deleg.revoke_reason == "cancelled"

    # 新建一条建议并由真人忽略 (dismiss)
    step_resp = json_client.post(
        f"/api/v1/agent/runs/{run_id}/suggestion-step",
        json={"kind": "inventory.alert", "module": "inv"},
    )
    assert step_resp.status_code == 200
    sug_id = step_resp.json()["suggestionId"]

    # 乐观锁版本冲突返回 409，正确版本与 comment/reason 可通过
    bad_dismiss = json_client.post(
        f"/api/v1/agent/suggestions/{sug_id}/dismiss",
        json={"comment": "忽略备注", "reason": "暂不处理", "expectedVersion": 99},
    )
    assert bad_dismiss.status_code == 409
    assert bad_dismiss.json()["code"] == "CONFLICT_VERSION"

    dismiss_resp = json_client.post(
        f"/api/v1/agent/suggestions/{sug_id}/dismiss",
        json={"comment": "忽略备注", "reason": "暂不处理", "expectedVersion": 1},
    )
    assert dismiss_resp.status_code == 200
    assert dismiss_resp.json()["status"] == "dismissed"

    list_sugs = json_client.get("/api/v1/agent/suggestions")
    assert list_sugs.status_code == 200
    assert list_sugs.json()["items"][0]["status"] == "dismissed"


def test_strict_schema_rejects_extra_fields_and_invalid_sort(json_client: TestClient) -> None:
    admin_user = _seed_user(json_client, "admin", username_prefix="strict")
    json_client.app.dependency_overrides[get_principal] = lambda: admin_user

    # 1. 多余未定义字段必须被严格 extra="forbid" 拦截返回 422
    assert (
        json_client.post(
            "/api/v1/agent/threads",
            json={"title": "正常标题", "unexpectedExtra": 123},
        ).status_code
        == 422
    )
    t_resp = json_client.post("/api/v1/agent/threads", json={"title": "严格校验会话"})
    assert t_resp.status_code == 201
    thread_id = t_resp.json()["id"]

    assert (
        json_client.post(
            f"/api/v1/agent/threads/{thread_id}/messages",
            json={
                "content": "hi",
                "initiator": {"userId": str(admin_user.user_id), "role": "admin", "extra": True},
            },
        ).status_code
        == 422
    )
    assert (
        json_client.post(
            f"/api/v1/agent/threads/{thread_id}/messages",
            json={
                "content": "hi",
                "initiator": {"userId": str(admin_user.user_id), "role": "admin"},
                "unknownField": "nope",
            },
        ).status_code
        == 422
    )
    assert (
        json_client.post(
            "/api/v1/agent/runs",
            json={
                "question": "hi",
                "initiator": {"userId": str(admin_user.user_id), "role": "admin"},
                "extraParam": "nope",
            },
        ).status_code
        == 422
    )
    r_resp = json_client.post(
        "/api/v1/agent/runs",
        json={
            "question": "hi",
            "initiator": {"userId": str(admin_user.user_id), "role": "admin"},
        },
    )
    assert r_resp.status_code == 200
    run_id = r_resp.json()["runId"]

    assert (
        json_client.post(
            f"/api/v1/agent/runs/{run_id}/suggestion-step",
            json={"kind": "x", "extraKey": 1},
        ).status_code
        == 422
    )
    assert (
        json_client.post(
            f"/api/v1/agent/runs/{run_id}/cancel",
            json={"reason": "cancel", "extraKey": 1},
        ).status_code
        == 422
    )
    assert (
        json_client.post(
            "/api/v1/agent/suggestions",
            json={"kind": "voucher.draft", "module": "gl", "bogus": "bad"},
        ).status_code
        == 422
    )
    step_resp = json_client.post(
        f"/api/v1/agent/runs/{run_id}/suggestion-step",
        json={"kind": "voucher.draft", "module": "gl"},
    )
    assert step_resp.status_code == 200
    sug_id = step_resp.json()["suggestionId"]
    assert (
        json_client.post(
            f"/api/v1/agent/suggestions/{sug_id}/dismiss",
            json={"comment": "ok", "extraKey": 1},
        ).status_code
        == 422
    )

    # 2. 未知 sort 字段不得静默回退，必须返回 422 VALIDATION_FAILED
    for bad_url in (
        "/api/v1/agent/threads?sort=unknownField",
        "/api/v1/agent/runs?sort=-nonExistent",
        f"/api/v1/agent/runs/{run_id}/steps?sort=badCol",
        "/api/v1/agent/suggestions?sort=illegalSort",
    ):
        resp = json_client.get(bad_url)
        assert resp.status_code == 422
        assert resp.json()["code"] == "VALIDATION_FAILED"
