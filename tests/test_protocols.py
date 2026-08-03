from __future__ import annotations

import pytest
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from app.main import app
from app.protocols import anthropic_to_chat, chat_stream_to_anthropic, chat_to_anthropic


def test_anthropic_request_translates_system_tools_and_content_blocks():
    payload = {
        "model": "auto",
        "system": [{"type": "text", "text": "You are a coding agent."}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Fix the tests"}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "I will inspect them."},
                    {"type": "tool_use", "id": "tool_1", "name": "read_file", "input": {"path": "x.py"}},
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tool_1", "content": "print('x')"}],
            },
        ],
        "tools": [{"name": "read_file", "description": "Read a file", "input_schema": {"type": "object"}}],
        "max_tokens": 2048,
    }

    translated = anthropic_to_chat(payload)

    assert translated["messages"][0] == {"role": "system", "content": "You are a coding agent."}
    assert translated["messages"][1] == {"role": "user", "content": "Fix the tests"}
    assert translated["messages"][2]["tool_calls"][0]["function"]["name"] == "read_file"
    assert translated["messages"][3] == {"role": "tool", "tool_call_id": "tool_1", "content": "print('x')"}
    assert translated["tools"][0]["function"]["parameters"] == {"type": "object"}
    assert translated["max_tokens"] == 2048


def test_chat_response_translates_text_tool_calls_finish_reason_and_usage():
    response = {
        "id": "chat_1",
        "model": "upstream-model",
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "I will read it.",
                    "tool_calls": [
                        {
                            "id": "tool_1",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": "{\"path\":\"x.py\"}"},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 7},
    }

    translated = chat_to_anthropic(response)

    assert translated["type"] == "message"
    assert translated["content"][0] == {"type": "text", "text": "I will read it."}
    assert translated["content"][1] == {
        "type": "tool_use",
        "id": "tool_1",
        "name": "read_file",
        "input": {"path": "x.py"},
    }
    assert translated["stop_reason"] == "tool_use"
    assert translated["usage"] == {"input_tokens": 12, "output_tokens": 7}


def test_anthropic_messages_endpoint_accepts_x_api_key_and_returns_native_shape(monkeypatch):
    async def fake_handle(req, api, authorization):
        assert api == "chat"
        assert authorization == "Bearer gateway-key"
        assert req.model == "auto"
        return JSONResponse(
            {
                "id": "chat_1",
                "model": "selected-model",
                "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            },
            headers={"x-amg-model": "balanced"},
        )

    monkeypatch.setattr("app.main._handle_request", fake_handle)
    with TestClient(app) as client:
        response = client.post(
            "/v1/messages",
            headers={"x-api-key": "gateway-key", "anthropic-version": "2023-06-01"},
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": "Reply OK"}],
                "max_tokens": 16,
            },
        )

    assert response.status_code == 200
    assert response.json()["content"] == [{"type": "text", "text": "OK"}]
    assert response.headers["x-amg-model"] == "balanced"
    assert int(response.headers["content-length"]) == len(response.content)


def test_anthropic_validation_errors_use_messages_error_shape():
    with TestClient(app) as client:
        response = client.post(
            "/v1/messages",
            json={"model": "auto", "messages": [{"role": "user", "content": "hello"}]},
        )
    assert response.status_code == 422
    assert response.json()["type"] == "error"
    assert response.json()["error"]["type"] == "invalid_request_error"


async def _chat_text_stream():
    yield b'data: {"id":"chat_1","model":"selected","choices":[{"delta":{"role":"assistant"}}]}\n\n'
    yield b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
    yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":1}}\n\n'
    yield b'data: [DONE]\n\n'


@pytest.mark.asyncio
async def test_chat_stream_translates_to_anthropic_sse_events():
    chunks = [chunk async for chunk in chat_stream_to_anthropic(_chat_text_stream())]
    body = b"".join(chunks).decode()
    assert "event: message_start" in body
    assert '"type": "content_block_delta"' in body
    assert '"text": "Hello"' in body
    assert '"stop_reason": "end_turn"' in body
    assert body.rstrip().endswith('data: {"type": "message_stop"}')


def test_anthropic_messages_endpoint_streams_native_events(monkeypatch):
    async def fake_handle(req, api, authorization):
        return StreamingResponse(_chat_text_stream(), media_type="text/event-stream")

    monkeypatch.setattr("app.main._handle_request", fake_handle)
    with TestClient(app) as client:
        response = client.post(
            "/v1/messages",
            headers={"x-api-key": "gateway-key"},
            json={"model": "auto", "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 16, "stream": True},
        )
    assert response.status_code == 200
    assert "event: message_start" in response.text
    assert "event: message_stop" in response.text
