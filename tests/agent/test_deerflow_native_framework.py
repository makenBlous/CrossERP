"""DeerFlow 原生框架能力集成测试：SqliteSaver、自动压缩、Task 子智能体、Todo 计划与附件上传。"""

# ruff: noqa: RUF001, RUF002, RUF003

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.agent.crypto import DEFAULT_MODEL_CONFIG_AAD, SecretKeyRing
from crosserp.agent.guard import set_ai_mode
from crosserp.agent.worker_adapter import DeerFlowSdkAdapter, resolve_worker_adapter
from crosserp.auth.roles import Role
from crosserp.db.migrate import downgrade_base, upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentCheckpoint,
    AgentRun,
    ModelConfigRecord,
    Sku,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.web.app import create_app


class _DeerFlowScenarioServer:
    """支持流式 tool_calls + Summarization 非流式 invoke 的本地 OpenAI 测试桩。"""

    def __init__(self, scenario: str) -> None:
        self.scenario = scenario
        self.host = "127.0.0.1"
        self.port = self._free_port()
        self.requests: list[dict[str, Any]] = []
        self.tool_names_seen: list[str] = []
        self.task_tool_desc: str = ""
        self.summary_calls = 0
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    def _sse_tool_call(self, call_id: str, name: str, args: dict[str, Any]) -> Iterator[str]:
        msg_id = f"chatcmpl-{call_id}-{uuid4().hex[:8]}"
        chunk = {
            "id": msg_id,
            "object": "chat.completion.chunk",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": f"{call_id}_{uuid4().hex[:6]}",
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(args, ensure_ascii=False),
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        }
        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    def _sse_text(self, text: str) -> Iterator[str]:
        msg_id = f"chatcmpl-txt-{uuid4().hex[:12]}"
        chunk1 = {
            "id": msg_id,
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}}],
        }
        chunk2 = {
            "id": msg_id,
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 15},
        }
        yield f"data: {json.dumps(chunk1, ensure_ascii=False)}\n\n"
        yield f"data: {json.dumps(chunk2, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    def _build_app(self) -> FastAPI:
        app = FastAPI()
        parent = self

        @app.post("/v1/chat/completions")
        async def chat_completions(request: Request) -> Any:
            body = await request.json()
            parent.requests.append(body)
            tools = body.get("tools", [])
            if tools and not parent.tool_names_seen:
                parent.tool_names_seen = [t["function"]["name"] for t in tools if "function" in t]
                for t in tools:
                    fn = t.get("function", {})
                    if fn.get("name") == "task":
                        parent.task_tool_desc = str(fn.get("description", ""))

            messages = body.get("messages", [])
            sys_text = "\n".join(
                str(m.get("content", "")) for m in messages if m.get("role") == "system"
            )
            all_text = "\n".join(str(m.get("content", "")) for m in messages)
            tool_msgs = [m for m in messages if m.get("role") == "tool"]

            summary_text_resp = "关键历史摘要：主 SKU 为 INT-DEER-001（便携钛杯），已记录全部背景。"
            # DeerFlowSummarizationMiddleware 可能按流式或非流式调用 model.invoke 发起摘要压缩
            if body.get("stream") is False:
                parent.summary_calls += 1
                return JSONResponse(
                    {
                        "id": f"chatcmpl-summary-{uuid4().hex[:8]}",
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": summary_text_resp,
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 25, "completion_tokens": 12},
                    }
                )
            if ("summary" in all_text.lower() or "summarize" in all_text.lower()) and not tools:
                parent.summary_calls += 1
                return StreamingResponse(
                    parent._sse_text(summary_text_resp),
                    media_type="text/event-stream",
                )

            # 仅匹配子智能体专属 system prompt，避免误匹配 Lead 描述
            if parent.scenario == "subagent_create" and (
                "你是 CrossERP 数据录入与关联核对子智能体" in sys_text
            ):
                if not tool_msgs:
                    return StreamingResponse(
                        parent._sse_tool_call(
                            "call_sub_exec",
                            "crosserp_execute",
                            {
                                "action": "Sku.create",
                                "internalSku": "INT-SUB-888",
                                "title": "子智能体建档钛合金水壶",
                                "brandName": "DeerBrand",
                                "categoryName": "户外饮具",
                            },
                        ),
                        media_type="text/event-stream",
                    )
                return StreamingResponse(
                    parent._sse_text("子智能体已完成建档 INT-SUB-888，结果已写库并附角标 [1]。"),
                    media_type="text/event-stream",
                )

            if parent.scenario == "subagent_create":
                if not tool_msgs:
                    return StreamingResponse(
                        parent._sse_tool_call(
                            "call_task_1",
                            "task",
                            {
                                "description": "录入新商品 INT-SUB-888",
                                "prompt": (
                                    "请使用 crosserp_execute 创建 SKU INT-SUB-888，"
                                    "标题为子智能体建档钛合金水壶。"
                                ),
                                "subagent_type": "erp-data-entry",
                            },
                        ),
                        media_type="text/event-stream",
                    )
                return StreamingResponse(
                    parent._sse_text("已通过 erp-data-entry 子智能体完成建档 INT-SUB-888 [1]。"),
                    media_type="text/event-stream",
                )

            if parent.scenario == "todo_guard":
                # 第1步创建 todo；第2步误直接结束被拦截；第3步完成；第4步收口
                write_todo_calls = sum(
                    1
                    for m in messages
                    if m.get("role") == "assistant"
                    for tc in m.get("tool_calls", [])
                    if tc.get("function", {}).get("name") == "write_todos"
                )
                has_todo_reminder = any(
                    "incomplete todo items" in str(m.get("content", "")).lower() for m in messages
                )
                if write_todo_calls == 0:
                    return StreamingResponse(
                        parent._sse_tool_call(
                            "call_todo_1",
                            "write_todos",
                            {
                                "todos": [
                                    {
                                        "content": "核对店铺总览",
                                        "status": "in_progress",
                                    }
                                ]
                            },
                        ),
                        media_type="text/event-stream",
                    )
                if write_todo_calls == 1 and not has_todo_reminder:
                    # 尝试提前结束回复，应被 DeerFlow TodoMiddleware 拦截并退回重调模型
                    return StreamingResponse(
                        parent._sse_text("提前草率结束（将被拦截）"),
                        media_type="text/event-stream",
                    )
                if write_todo_calls == 1 and has_todo_reminder:
                    return StreamingResponse(
                        parent._sse_tool_call(
                            "call_todo_2",
                            "write_todos",
                            {
                                "todos": [
                                    {
                                        "content": "核对店铺总览",
                                        "status": "completed",
                                    }
                                ]
                            },
                        ),
                        media_type="text/event-stream",
                    )
                return StreamingResponse(
                    parent._sse_text("全部待办已完成，最终答复收口。"),
                    media_type="text/event-stream",
                )

            if parent.scenario == "upload_csv":
                if not tool_msgs:
                    return StreamingResponse(
                        parent._sse_tool_call(
                            "call_up_list",
                            "list_uploaded_files",
                            {},
                        ),
                        media_type="text/event-stream",
                    )
                if len(tool_msgs) == 1:
                    return StreamingResponse(
                        parent._sse_tool_call(
                            "call_up_read",
                            "crosserp_upload_read",
                            {
                                "filename": "/mnt/user-data/uploads/batch_import.csv",
                                "startLine": 1,
                                "endLine": 20,
                            },
                        ),
                        media_type="text/event-stream",
                    )
                if len(tool_msgs) == 2:
                    return StreamingResponse(
                        parent._sse_tool_call(
                            "call_up_exec",
                            "crosserp_execute",
                            {
                                "action": "Sku.create",
                                "internalSku": "INT-CSV-101",
                                "title": "批量表导入户外灯",
                                "brandName": "LumisPro",
                                "categoryName": "露营照明",
                            },
                        ),
                        media_type="text/event-stream",
                    )
                return StreamingResponse(
                    parent._sse_text("已读取附件并创建 SKU INT-CSV-101 [1]。"),
                    media_type="text/event-stream",
                )

            if parent.scenario == "clarify_empty":
                return StreamingResponse(
                    parent._sse_tool_call(
                        "call_clarify_1",
                        "ask_clarification",
                        {
                            "question": "请确认新品的品牌名称与类目后再执行录入。",
                            "clarification_type": "missing_info",
                        },
                    ),
                    media_type="text/event-stream",
                )

            if parent.scenario == "summarization":
                # 验证第三轮提问前触发摘要且仍可读出早期信息或摘要信息
                return StreamingResponse(
                    parent._sse_text(
                        f"已基于完整对话或压缩摘要回答：当前消息数={len(messages)}，摘要={all_text[:60]}"
                    ),
                    media_type="text/event-stream",
                )

            if parent.scenario == "guard_abort":
                if not tool_msgs:
                    return StreamingResponse(
                        parent._sse_tool_call(
                            "call_q_1",
                            "crosserp_query",
                            {"target": "overview"},
                        ),
                        media_type="text/event-stream",
                    )
                return StreamingResponse(
                    parent._sse_text("不应到达此处"),
                    media_type="text/event-stream",
                )

            return StreamingResponse(
                parent._sse_text("默认响应"),
                media_type="text/event-stream",
            )

        return app

    def __enter__(self) -> _DeerFlowScenarioServer:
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
        raise RuntimeError("Fake scenario server failed to start")

    def __exit__(self, *_exc: object) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)


@pytest.fixture
def isolated_df_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, Engine, str, str]]:
    monkeypatch.setenv("CROSSERP_FILES_DIR", str(tmp_path / "files"))
    monkeypatch.setenv("CROSSERP_DEERFLOW_HOME", str(tmp_path / "df_home"))
    monkeypatch.delenv("CROSSERP_AGENT_WORKER_MODE", raising=False)
    url = sqlite_file_url(tmp_path / "df_native.db")
    monkeypatch.setenv("CROSSERP_DATABASE_URL", url)
    upgrade_head(url)
    engine = make_engine(url)
    app = create_app(database_url=url)
    with TestClient(app) as client:
        with Session(engine) as s, s.begin():
            user = create_user(
                s,
                username="df_admin",
                password="Df-admin-password-123",
                display_name="管理员",
                roles=tuple(Role),
            )
            admin_id = str(user.id)

        login_resp = client.post(
            "/api/v1/auth/login",
            json={"username": "df_admin", "password": "Df-admin-password-123"},
        )
        assert login_resp.status_code == 200
        csrf = client.cookies.get("crosserp_csrf") or ""

        try:
            yield client, engine, admin_id, csrf
        finally:
            engine.dispose()
            downgrade_base(url)


def _seed_model(engine: Engine, base_url: str, model: str = "qwen-max") -> None:
    _, cipher = SecretKeyRing.from_env().encrypt("sk-df-test", aad=DEFAULT_MODEL_CONFIG_AAD)
    now = datetime.now(UTC)
    with Session(engine) as s, s.begin():
        existing = s.scalar(
            select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default")
        )
        if existing is None:
            s.add(
                ModelConfigRecord(
                    id=uuid4(),
                    config_key="default",
                    base_url=base_url,
                    model=model,
                    api_key_ciphertext=cipher,
                    masked_api_key="sk-d****test",
                    key_version="v1",
                    temperature_text="0.1",
                    max_tokens=2048,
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
            existing.api_key_ciphertext = cipher
            existing.updated_at = now


def test_deerflow_subagent_delegation_and_safety_redlines(
    isolated_df_env: tuple[TestClient, Engine, str, str],
) -> None:
    client, engine, admin_id, csrf = isolated_df_env

    with _DeerFlowScenarioServer("subagent_create") as srv:
        _seed_model(engine, srv.base_url)
        with Session(engine) as s:
            assert isinstance(resolve_worker_adapter(s), DeerFlowSdkAdapter)

        t_resp = client.post(
            "/api/v1/agent/threads",
            json={"title": "子智能体测试"},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        assert t_resp.status_code == 201
        tid = t_resp.json()["id"]

        msg_resp = client.post(
            f"/api/v1/agent/threads/{tid}/messages",
            json={
                "content": "请派发子智能体创建一个新品 INT-SUB-888",
                "initiator": {"userId": admin_id, "role": "admin"},
                "stream": False,
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        assert msg_resp.status_code == 200, msg_resp.text
        body = msg_resp.json()
        assert "INT-SUB-888" in body["answer"]
        tool_names = [step["toolName"] for step in body["steps"]]
        assert "crosserp_execute" in tool_names
        assert "task" in tool_names

        # 安全红线：严禁露出 bash 工具或 bash 子智能体
        assert "bash" not in srv.tool_names_seen
        assert "write_file" not in srv.tool_names_seen
        assert "- bash:" not in srv.task_tool_desc.lower()

    with Session(engine) as s:
        sku = s.scalar(select(Sku).where(Sku.internal_sku == "INT-SUB-888"))
        assert sku is not None
        assert "钛合金水壶" in sku.title


def test_deerflow_todo_middleware_prevents_premature_exit(
    isolated_df_env: tuple[TestClient, Engine, str, str],
) -> None:
    client, engine, admin_id, csrf = isolated_df_env

    with _DeerFlowScenarioServer("todo_guard") as srv:
        _seed_model(engine, srv.base_url)
        t_resp = client.post(
            "/api/v1/agent/threads",
            json={"title": "长任务待办拦截测试"},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        tid = t_resp.json()["id"]

        msg_resp = client.post(
            f"/api/v1/agent/threads/{tid}/messages",
            json={
                "content": "执行多步核对任务，先创建待办",
                "initiator": {"userId": admin_id, "role": "admin"},
                "stream": False,
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        assert msg_resp.status_code == 200, msg_resp.text
        # 写todo -> 提前结束被拦截 -> 注入reminder -> 标记completed -> 收口（共4轮）
        assert len(srv.requests) == 4
        assert msg_resp.json()["answer"] == "全部待办已完成，最终答复收口。"


def test_deerflow_native_summarization_and_checkpointer(
    isolated_df_env: tuple[TestClient, Engine, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, engine, admin_id, csrf = isolated_df_env
    monkeypatch.setenv("CROSSERP_AGENT_SUMMARY_TRIGGER_MESSAGES", "4")
    monkeypatch.setenv("CROSSERP_AGENT_SUMMARY_KEEP_MESSAGES", "2")

    with _DeerFlowScenarioServer("summarization") as srv:
        _seed_model(engine, srv.base_url)
        t_resp = client.post(
            "/api/v1/agent/threads",
            json={"title": "上下文压缩测试"},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        tid = t_resp.json()["id"]

        for turn in range(1, 5):
            r = client.post(
                f"/api/v1/agent/threads/{tid}/messages",
                json={
                    "content": f"第 {turn} 轮测试：核心代码 INT-DEER-001",
                    "initiator": {"userId": admin_id, "role": "admin"},
                    "stream": False,
                },
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
            )
            assert r.status_code == 200, r.text

        assert srv.summary_calls >= 1

    with Session(engine) as s:
        cp = s.scalar(
            select(AgentCheckpoint)
            .where(AgentCheckpoint.thread_id == UUID(tid))
            .order_by(AgentCheckpoint.expected_version.desc())
        )
        assert cp is not None
        assert cp.state_json.get("engine") == "deerflow"
        assert "INT-DEER-001" in str(cp.state_json.get("summaryText", ""))


def test_deerflow_upload_files_to_read_and_create_sku(
    isolated_df_env: tuple[TestClient, Engine, str, str],
) -> None:
    client, engine, admin_id, csrf = isolated_df_env

    csv_text = (
        "internalSku,title,brandName,categoryName\nINT-CSV-101,批量表导入户外灯,LumisPro,露营照明\n"
    )
    csv_bytes = csv_text.encode()
    upload_resp = client.post(
        "/api/v1/files",
        files={"file": ("batch_import.csv", csv_bytes, "text/csv")},
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
    )
    assert upload_resp.status_code == 201, upload_resp.text
    file_id = upload_resp.json()["fileId"]

    with _DeerFlowScenarioServer("upload_csv") as srv:
        _seed_model(engine, srv.base_url)
        t_resp = client.post(
            "/api/v1/agent/threads",
            json={"title": "附件导入建档测试"},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        tid = t_resp.json()["id"]

        msg_resp = client.post(
            f"/api/v1/agent/threads/{tid}/messages",
            json={
                "content": "读取附件 batch_import.csv 并录入新商品",
                "initiator": {"userId": admin_id, "role": "admin"},
                "stream": False,
                "pageContext": {
                    "pageName": "智能体对话",
                    "route": "/agent/chat",
                    "uploadedFileIds": [file_id],
                },
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        assert msg_resp.status_code == 200, msg_resp.text
        body = msg_resp.json()
        assert "INT-CSV-101" in body["answer"]
        tool_names = [s["toolName"] for s in body["steps"]]
        assert "list_uploaded_files" in tool_names
        assert "crosserp_upload_read" in tool_names
        assert "crosserp_execute" in tool_names
        list_steps = [s for s in body["steps"] if s["toolName"] == "list_uploaded_files"]
        assert list_steps
        assert "batch_import.csv" in str(list_steps[0]["output"])
        assert "No uploads directory" not in str(list_steps[0]["output"])

        # 同会话第 2 轮不带 pageContext 时，不重复注入上一轮 uploadedFileIds
        follow_resp = client.post(
            f"/api/v1/agent/threads/{tid}/messages",
            json={
                "content": "顺便总结一下",
                "initiator": {"userId": admin_id, "role": "admin"},
                "stream": False,
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        assert follow_resp.status_code == 200, follow_resp.text

    with Session(engine) as s:
        sku = s.scalar(select(Sku).where(Sku.internal_sku == "INT-CSV-101"))
        assert sku is not None


def test_deerflow_guard_aborts_immediately_when_ai_turned_off(
    isolated_df_env: tuple[TestClient, Engine, str, str],
) -> None:
    client, engine, admin_id, csrf = isolated_df_env

    with _DeerFlowScenarioServer("guard_abort") as srv:
        _seed_model(engine, srv.base_url)
        t_resp = client.post(
            "/api/v1/agent/threads",
            json={"title": "实时关闭AI熔断测试"},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        tid = t_resp.json()["id"]

        # 通过挂钩在下一次请求来临后立即将 ai_mode 设为 off
        orig_app = client.app
        _ = orig_app
        with Session(engine) as s, s.begin():
            set_ai_mode(s, "off", updated_by=None)

        blocked = client.post(
            f"/api/v1/agent/threads/{tid}/messages",
            json={
                "content": "尝试调用查询",
                "initiator": {"userId": admin_id, "role": "admin"},
                "stream": False,
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        assert blocked.status_code == 409
        assert len(srv.requests) == 0

        # 恢复开关后测试在运行途中（第一轮工具完成前/后）关闭 AI 立即中断 AgentRun
        with Session(engine) as s, s.begin():
            set_ai_mode(s, "normal", updated_by=None)

        from crosserp.agent import worker_adapter as wa

        orig_invoke = wa._invoke_inprocess_tool

        def _turn_off_midflight(sess: Session, **kwargs: Any) -> Any:
            res = orig_invoke(sess, **kwargs)
            set_ai_mode(sess, "off", updated_by=None)
            return res

        wa._invoke_inprocess_tool = _turn_off_midflight  # type: ignore[assignment]
        try:
            mid_resp = client.post(
                f"/api/v1/agent/threads/{tid}/messages",
                json={
                    "content": "执行中途关闭测试",
                    "initiator": {"userId": admin_id, "role": "admin"},
                    "stream": False,
                },
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
            )
            assert mid_resp.status_code == 409
        finally:
            wa._invoke_inprocess_tool = orig_invoke  # type: ignore[assignment]

    with Session(engine) as s:
        runs = list(s.scalars(select(AgentRun).order_by(AgentRun.created_at.desc())))
        assert runs[0].status == "failed"
        assert runs[0].error_code == "AI_MODE_OFF"


def test_deerflow_clarification_populates_answer_and_persists_message(
    isolated_df_env: tuple[TestClient, Engine, str, str],
) -> None:
    client, engine, admin_id, csrf = isolated_df_env

    with _DeerFlowScenarioServer("clarify_empty") as srv:
        _seed_model(engine, srv.base_url)
        t_resp = client.post(
            "/api/v1/agent/threads",
            json={"title": "澄清消息正文兜底测试"},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        tid = t_resp.json()["id"]

        msg_resp = client.post(
            f"/api/v1/agent/threads/{tid}/messages",
            json={
                "content": "帮我直接录一个新品",
                "initiator": {"userId": admin_id, "role": "admin"},
                "stream": False,
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": str(uuid4())},
        )
        assert msg_resp.status_code == 200, msg_resp.text
        body = msg_resp.json()
        assert "请确认新品的品牌名称与类目后再执行录入" in body["answer"]

        list_resp = client.get(f"/api/v1/agent/threads/{tid}/messages")
        assert list_resp.status_code == 200
        assistant_msgs = [m for m in list_resp.json()["items"] if m["role"] == "assistant"]
        assert assistant_msgs
        assert "请确认新品的品牌名称与类目后再执行录入" in assistant_msgs[-1]["content"]
