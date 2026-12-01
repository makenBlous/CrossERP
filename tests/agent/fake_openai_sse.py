"""本地隔离端口确定性 OpenAI 兼容 SSE 测试服务桩(供 P4 集成测试使用)."""

# ruff: noqa: RUF002

from __future__ import annotations

import json
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class FakeOpenAISSE:
    """确定性 SSE 模型测试桩：支持纯文本流及 tool_calls 两轮闭环。"""

    reply_text: str = "这是确定性 SSE 模型回复"
    tool_call_name: str | None = None
    tool_call_args: dict[str, Any] = field(default_factory=dict)
    host: str = "127.0.0.1"
    port: int = field(default_factory=_pick_free_port)
    _server: uvicorn.Server | None = field(default=None, init=False)
    _thread: threading.Thread | None = field(default=None, init=False)
    received_requests: list[dict[str, Any]] = field(default_factory=list, init=False)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    def _build_app(self) -> FastAPI:
        app = FastAPI()
        parent = self

        @app.post("/v1/chat/completions")
        async def chat_completions(request: Request) -> Any:
            body = await request.json()
            parent.received_requests.append(body)
            req_seq = len(parent.received_requests)
            messages = body.get("messages", [])
            last_user_idx = -1
            for idx, msg in enumerate(messages):
                if msg.get("role") == "user" and msg.get("name") not in {
                    "todo_completion_reminder",
                    "loop_warning",
                }:
                    last_user_idx = idx
            turn_messages = messages[last_user_idx + 1 :] if last_user_idx >= 0 else messages
            has_tool_result = any(m.get("role") == "tool" for m in turn_messages)

            if body.get("stream") is False:
                return JSONResponse(
                    {
                        "id": f"chatcmpl-fake-sync-{req_seq}",
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": parent.reply_text},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 8},
                    }
                )

            def event_stream():
                if parent.tool_call_name and not has_tool_result:
                    args_json = json.dumps(parent.tool_call_args, ensure_ascii=False)
                    mid = max(len(args_json) // 2, 1)
                    tc_msg_id = f"chatcmpl-fake-tc-{req_seq}"
                    tc_call_id = f"call_fake_{req_seq}"
                    chunks = [
                        {
                            "id": tc_msg_id,
                            "object": "chat.completion.chunk",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "role": "assistant",
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": tc_call_id,
                                                "type": "function",
                                                "function": {
                                                    "name": parent.tool_call_name,
                                                    "arguments": args_json[:mid],
                                                },
                                            }
                                        ],
                                    },
                                }
                            ],
                        },
                        {
                            "id": tc_msg_id,
                            "object": "chat.completion.chunk",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "function": {"arguments": args_json[mid:]},
                                            }
                                        ]
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                        },
                    ]
                    for item in chunks:
                        yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                    return

                text = parent.reply_text
                txt_msg_id = f"chatcmpl-fake-txt-{req_seq}"
                step = max(len(text) // 3, 1)
                for pos in range(0, len(text), step):
                    chunk = {
                        "id": txt_msg_id,
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {"content": text[pos : pos + step]}}],
                    }
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                usage_chunk = {
                    "id": txt_msg_id,
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8},
                }
                yield f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(event_stream(), media_type="text/event-stream")

        return app

    def __enter__(self) -> FakeOpenAISSE:
        config = uvicorn.Config(
            self._build_app(), host=self.host, port=self.port, log_level="warning"
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                if s.connect_ex((self.host, self.port)) == 0:
                    return self
            time.sleep(0.02)
        raise RuntimeError(f"FakeOpenAISSE 启动超时: {self.host}:{self.port}")

    def __exit__(self, *_exc: object) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
