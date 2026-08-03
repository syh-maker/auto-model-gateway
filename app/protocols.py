from __future__ import annotations

import json
import uuid
from typing import Any, AsyncIterator


def _text_from_blocks(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return str(value or "")
    return "\n".join(
        str(block.get("text", ""))
        for block in value
        if isinstance(block, dict) and block.get("type") == "text"
    )


def _anthropic_content_to_chat(role: str, content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"role": role, "content": content}]
    if not isinstance(content, list):
        return [{"role": role, "content": str(content or "")}]

    if role == "assistant":
        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text_parts.append(str(block.get("text", "")))
            elif block.get("type") == "tool_use":
                tool_calls.append(
                    {
                        "id": str(block.get("id") or f"tool_{uuid.uuid4().hex}"),
                        "type": "function",
                        "function": {
                            "name": str(block.get("name", "")),
                            "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                        },
                    }
                )
        message: dict[str, Any] = {"role": "assistant", "content": "\n".join(text_parts) or None}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return [message]

    messages: list[dict[str, Any]] = []
    user_blocks: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "tool_result":
            tool_content = block.get("content", "")
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(block.get("tool_use_id", "")),
                    "content": _text_from_blocks(tool_content),
                }
            )
        elif block_type == "text":
            user_blocks.append({"type": "text", "text": str(block.get("text", ""))})
        elif block_type == "image":
            source = block.get("source", {}) if isinstance(block.get("source"), dict) else {}
            if source.get("type") == "base64":
                media_type = str(source.get("media_type", "image/png"))
                url = f"data:{media_type};base64,{source.get('data', '')}"
                user_blocks.append({"type": "image_url", "image_url": {"url": url}})
            elif source.get("type") == "url":
                user_blocks.append({"type": "image_url", "image_url": {"url": str(source.get("url", ""))}})
    if user_blocks:
        content_value: Any = user_blocks[0]["text"] if len(user_blocks) == 1 and user_blocks[0]["type"] == "text" else user_blocks
        messages.insert(0, {"role": "user", "content": content_value})
    return messages or [{"role": "user", "content": ""}]


def anthropic_to_chat(payload: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "model": str(payload.get("model") or "auto"),
        "messages": [],
        "stream": bool(payload.get("stream", False)),
    }
    system = payload.get("system")
    if system:
        result["messages"].append({"role": "system", "content": _text_from_blocks(system)})
    for message in payload.get("messages", []):
        if isinstance(message, dict):
            result["messages"].extend(
                _anthropic_content_to_chat(str(message.get("role", "user")), message.get("content", ""))
            )
    if payload.get("tools"):
        result["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": str(tool.get("name", "")),
                    "description": str(tool.get("description", "")),
                    "parameters": tool.get("input_schema", {"type": "object"}),
                },
            }
            for tool in payload["tools"]
            if isinstance(tool, dict)
        ]
    if payload.get("tool_choice"):
        choice = payload["tool_choice"]
        if isinstance(choice, dict) and choice.get("type") == "tool":
            result["tool_choice"] = {"type": "function", "function": {"name": str(choice.get("name", ""))}}
        elif isinstance(choice, dict) and choice.get("type") in {"auto", "any", "none"}:
            result["tool_choice"] = "required" if choice["type"] == "any" else choice["type"]
    if payload.get("max_tokens") is not None:
        result["max_tokens"] = payload["max_tokens"]
    if payload.get("temperature") is not None:
        result["temperature"] = payload["temperature"]
    if payload.get("top_p") is not None:
        result["top_p"] = payload["top_p"]
    if payload.get("stop_sequences"):
        result["stop"] = payload["stop_sequences"]
    if payload.get("metadata"):
        result["metadata"] = payload["metadata"]
    if payload.get("amg"):
        result["amg"] = payload["amg"]
    return result


def _json_arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(str(value or "{}"))
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except (json.JSONDecodeError, TypeError, ValueError):
        return {"raw": str(value or "")}


def chat_to_anthropic(response: dict[str, Any]) -> dict[str, Any]:
    choices = response.get("choices") if isinstance(response.get("choices"), list) else []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    content: list[dict[str, Any]] = []
    text = message.get("content")
    if isinstance(text, str) and text:
        content.append({"type": "text", "text": text})
    for call in message.get("tool_calls", []) if isinstance(message.get("tool_calls"), list) else []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        content.append(
            {
                "type": "tool_use",
                "id": str(call.get("id") or f"tool_{uuid.uuid4().hex}"),
                "name": str(function.get("name", "")),
                "input": _json_arguments(function.get("arguments")),
            }
        )
    finish = str(choice.get("finish_reason") or "stop")
    stop_reason = {"tool_calls": "tool_use", "length": "max_tokens", "stop": "end_turn"}.get(finish, "end_turn")
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
    return {
        "id": str(response.get("id") or f"msg_{uuid.uuid4().hex}"),
        "type": "message",
        "role": "assistant",
        "content": content,
        "model": str(response.get("model") or "auto"),
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0),
            "output_tokens": int(usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0),
        },
    }


def _anthropic_sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


async def chat_stream_to_anthropic(source: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Convert Chat Completions SSE into Anthropic Messages SSE."""
    buffer = b""
    started = False
    text_started = False
    tool_blocks: dict[int, int] = {}
    next_block = 0
    stop_reason = "end_turn"
    input_tokens = 0
    output_tokens = 0

    async for chunk in source:
        buffer += chunk.replace(b"\r\n", b"\n")
        while b"\n\n" in buffer:
            raw, buffer = buffer.split(b"\n\n", 1)
            data_lines = [line[5:].strip() for line in raw.split(b"\n") if line.startswith(b"data:")]
            if not data_lines:
                continue
            encoded = b"\n".join(data_lines)
            if encoded == b"[DONE]":
                continue
            try:
                event = json.loads(encoded)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue
            if event.get("error"):
                yield _anthropic_sse("error", {"type": "error", "error": event["error"]})
                return
            if not started:
                started = True
                yield _anthropic_sse(
                    "message_start",
                    {
                        "type": "message_start",
                        "message": {
                            "id": str(event.get("id") or f"msg_{uuid.uuid4().hex}"),
                            "type": "message",
                            "role": "assistant",
                            "content": [],
                            "model": str(event.get("model") or "auto"),
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": 0, "output_tokens": 0},
                        },
                    },
                )
            usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
            input_tokens = int(usage.get("prompt_tokens", usage.get("input_tokens", input_tokens)) or input_tokens)
            output_tokens = int(usage.get("completion_tokens", usage.get("output_tokens", output_tokens)) or output_tokens)
            choices = event.get("choices") if isinstance(event.get("choices"), list) else []
            choice = choices[0] if choices and isinstance(choices[0], dict) else {}
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            text = delta.get("content")
            if isinstance(text, str) and text:
                if not text_started:
                    text_started = True
                    next_block += 1
                    yield _anthropic_sse(
                        "content_block_start",
                        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    )
                yield _anthropic_sse(
                    "content_block_delta",
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
                )
            for call in delta.get("tool_calls", []) if isinstance(delta.get("tool_calls"), list) else []:
                if not isinstance(call, dict):
                    continue
                source_index = int(call.get("index", 0))
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                if source_index not in tool_blocks:
                    block_index = next_block
                    next_block += 1
                    tool_blocks[source_index] = block_index
                    yield _anthropic_sse(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": block_index,
                            "content_block": {
                                "type": "tool_use",
                                "id": str(call.get("id") or f"tool_{uuid.uuid4().hex}"),
                                "name": str(function.get("name", "")),
                                "input": {},
                            },
                        },
                    )
                arguments = function.get("arguments")
                if isinstance(arguments, str) and arguments:
                    yield _anthropic_sse(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": tool_blocks[source_index],
                            "delta": {"type": "input_json_delta", "partial_json": arguments},
                        },
                    )
            finish = choice.get("finish_reason")
            if finish:
                stop_reason = {"tool_calls": "tool_use", "length": "max_tokens", "stop": "end_turn"}.get(
                    str(finish), "end_turn"
                )

    if not started:
        yield _anthropic_sse(
            "error",
            {"type": "error", "error": {"type": "upstream_stream_error", "message": "Empty upstream stream"}},
        )
        return
    if text_started:
        yield _anthropic_sse("content_block_stop", {"type": "content_block_stop", "index": 0})
    for block_index in tool_blocks.values():
        yield _anthropic_sse("content_block_stop", {"type": "content_block_stop", "index": block_index})
    yield _anthropic_sse(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        },
    )
    yield _anthropic_sse("message_stop", {"type": "message_stop"})
