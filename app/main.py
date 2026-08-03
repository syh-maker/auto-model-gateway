from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from .auth import Principal, authenticate, configured_key_roles, configured_keys, require_admin
from .config import settings
from .observability import configure_logging  # noqa: F401
from .pending_store import (
    PendingBusy,
    PendingForbidden,
    PendingNotFound,
    PendingStoreError,
    PendingTerminal,
    pending_store,
)
from .providers import (
    ManagedUpstreamStream,
    StreamOutcome,
    close_clients,
    prepare_stream,
    provider_available,
    proxy_json,
)
from .reliability import circuits
from .router import resolve_route
from .protocols import anthropic_to_chat, chat_stream_to_anthropic, chat_to_anthropic
from .schemas import AnthropicRequest, ChatRequest, ConfirmRequest, ResponseRequest, RouteDecision
from .selector import EFFORT_ORDER, RouteUnavailableError, parse_model_spec, select_route
from .task_analysis import extract_request_context


logger = logging.getLogger("amg.main")
LEGACY_ROUTER_METADATA_KEYS = {"profile", "allowed_models", "reasoning_effort", "max_estimated_cost_usd"}
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
MODEL_NOTICE_RE = re.compile(r"<!--\s*AMG_MODEL_NOTICE:(\{[^<>]*\})\s*-->")


@asynccontextmanager
async def lifespan(_: FastAPI):
    pending_store.cleanup()
    yield
    await close_clients()


app = FastAPI(title="Auto Model Gateway", version="1.0.0", lifespan=lifespan)


def _serializable_validation_errors(exc: Any) -> list[dict[str, Any]]:
    # Pydantic may place the original ValueError object inside ctx, which cannot
    # be passed directly to JSONResponse. Preserve useful detail without letting
    # the validation error handler itself become a 500.
    return json.loads(json.dumps(exc.errors(), ensure_ascii=False, default=str))


@app.exception_handler(HTTPException)
async def protocol_http_error(request: Request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, dict) and "message" in detail:
        error = detail
    else:
        error = {
            "message": str(detail),
            "type": "gateway_error",
            "code": f"http_{exc.status_code}",
        }
    if request.url.path == "/v1/messages":
        error_type = {
            401: "authentication_error",
            403: "permission_error",
            404: "not_found_error",
            429: "rate_limit_error",
        }.get(exc.status_code, "api_error" if exc.status_code >= 500 else "invalid_request_error")
        return JSONResponse(
            status_code=exc.status_code,
            content={"type": "error", "error": {"type": error_type, "message": error["message"]}},
            headers=exc.headers,
        )
    return JSONResponse(status_code=exc.status_code, content={"error": error}, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def protocol_validation_error(request: Request, exc: RequestValidationError):
    if request.url.path == "/v1/messages":
        return JSONResponse(
            status_code=422,
            content={
                "type": "error",
                "error": {"type": "invalid_request_error", "message": "Invalid request payload"},
            },
        )
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "message": "Invalid request payload",
                "type": "invalid_request_error",
                "code": "validation_error",
                "details": _serializable_validation_errors(exc),
            }
        },
    )




@app.exception_handler(Exception)
async def protocol_unhandled_error(request: Request, exc: Exception):
    request_id = getattr(request.state, "request_id", None) or request.headers.get("x-request-id")
    logger.exception("Unhandled gateway exception", extra={"request_id": request_id})
    if request.url.path == "/v1/messages":
        return JSONResponse(
            status_code=500,
            content={"type": "error", "error": {"type": "api_error", "message": "Internal server error"}},
            headers={"X-Request-ID": request_id} if request_id else None,
        )
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "message": "Internal gateway error",
                "type": "gateway_internal_error",
                "code": "internal_error",
            }
        },
        headers={"X-Request-ID": request_id} if request_id else None,
    )


def _safe_request_id(value: str | None) -> str:
    if value and REQUEST_ID_RE.fullmatch(value):
        return value
    return "amgreq_" + uuid.uuid4().hex


@app.middleware("http")
async def request_guard(request: Request, call_next):
    request_id = _safe_request_id(request.headers.get("x-request-id"))
    request.state.request_id = request_id
    started = time.perf_counter()
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > settings.max_request_bytes:
                return JSONResponse(
                    status_code=413,
                    content={"error": {"message": "Request body exceeds AMG_MAX_REQUEST_BYTES", "type": "request_too_large"}},
                    headers={"X-Request-ID": request_id},
                )
        except ValueError:
            pass
    if request.method in {"POST", "PUT", "PATCH"}:
        # Read incrementally so a chunked request cannot force the gateway to
        # buffer an unbounded body before the size check runs. Starlette reuses
        # ``request._body`` for downstream parsers after the middleware.
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > settings.max_request_bytes:
                return JSONResponse(
                    status_code=413,
                    content={
                        "error": {
                            "message": "Request body exceeds AMG_MAX_REQUEST_BYTES",
                            "type": "request_too_large",
                        }
                    },
                    headers={"X-Request-ID": request_id},
                )
            chunks.append(chunk)
        request._body = b"".join(chunks)  # type: ignore[attr-defined]
    # The global exception handler logs unexpected failures once with the same
    # request ID. Avoid duplicate stack traces in middleware.
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    logger.info(
        "%s %s -> %s",
        request.method,
        request.url.path,
        response.status_code,
        extra={"request_id": request_id, "status_code": response.status_code, "duration_ms": duration_ms},
    )
    return response


def _principal(authorization: str | None) -> Principal:
    return authenticate(authorization)


def _admin_principal(authorization: str | None) -> Principal:
    return require_admin(authenticate(authorization))


def _routing_options(payload: dict[str, Any]) -> dict[str, Any]:
    options: dict[str, Any] = {}
    top_level = payload.get("amg")
    if top_level is not None and not isinstance(top_level, dict):
        raise HTTPException(400, "amg must be a JSON object")
    if isinstance(top_level, dict):
        options.update(top_level)
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        nested = metadata.get("amg")
        if nested is not None and not isinstance(nested, dict):
            raise HTTPException(400, "metadata.amg must be a JSON object")
        if isinstance(nested, dict):
            options.update(nested)
        if bool(settings.runtime.get("accept_legacy_metadata_route_keys", False)):
            for key in LEGACY_ROUTER_METADATA_KEYS:
                if key in metadata and key not in options:
                    options[key] = metadata[key]
    return options


def _upstream_payload(payload: dict[str, Any]) -> dict[str, Any]:
    result = dict(payload)
    result.pop("amg", None)
    metadata = result.get("metadata")
    if isinstance(metadata, dict):
        cleaned = dict(metadata)
        cleaned.pop("amg", None)
        if bool(settings.runtime.get("accept_legacy_metadata_route_keys", False)):
            for key in LEGACY_ROUTER_METADATA_KEYS:
                cleaned.pop(key, None)
        if cleaned:
            result["metadata"] = cleaned
        else:
            result.pop("metadata", None)
    return result


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                value = item.get("text") or item.get("content")
                if isinstance(value, str):
                    parts.append(value)
        return "\n".join(parts)
    return ""


def _last_model_notice_state(payload: dict[str, Any]) -> dict[str, Any] | None:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        matches = list(MODEL_NOTICE_RE.finditer(_message_text(message.get("content"))))
        if not matches:
            continue
        try:
            value = json.loads(matches[-1].group(1))
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(value, dict):
            return value
    return None


def _model_notice(payload: dict[str, Any], requested_model: str, actual: Any) -> str | None:
    """Return a visible route notice only for a new conversation or route/model change.

    State is carried in the assistant history, so no server-global session map can
    leak state across users or lose it on restart. If a client omits assistant
    history, the request is conservatively treated as a new conversation.
    """
    state = {
        "route": requested_model,
        "alias": str(actual.model_alias),
        "upstream": str(actual.upstream_model),
        "effort": str(actual.reasoning_effort),
    }
    if _last_model_notice_state(payload) == state:
        return None
    cfg = settings.models.get(str(actual.model_alias), {})
    display = str(cfg.get("display_name") or actual.upstream_model)
    upstream = str(actual.upstream_model)
    if requested_model.lower().startswith("auto"):
        source = f"由 {requested_model} 自动选择"
    else:
        source = f"通过 {requested_model} 直接选择"
    marker = json.dumps(state, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return f"> 当前模型：{display}（{upstream}，{source}）\n<!-- AMG_MODEL_NOTICE:{marker} -->\n\n"


def _inject_model_notice(result: dict[str, Any], api: str, notice: str | None) -> dict[str, Any]:
    if not notice:
        return result
    if api == "chat":
        choices = result.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, str):
                    message["content"] = notice + content
                elif isinstance(content, list):
                    message["content"] = [{"type": "text", "text": notice}, *content]
                elif content is None:
                    message["content"] = notice
        return result

    if isinstance(result.get("output_text"), str):
        result["output_text"] = notice + result["output_text"]
    output = result.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if isinstance(part, dict) and part.get("type") in {"output_text", "text"}:
                    text = part.get("text")
                    part["text"] = notice + (text if isinstance(text, str) else "")
                    return result
    nested = result.get("response")
    if isinstance(nested, dict):
        _inject_model_notice(nested, "responses", notice)
    return result


async def _prepend_chat_model_notice_stream(
    iterator: AsyncIterator[bytes], notice: str | None, actual: Any
) -> AsyncIterator[bytes]:
    if notice:
        event = {
            "id": "chatcmpl_amg_notice_" + uuid.uuid4().hex,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": str(actual.upstream_model),
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": notice},
                    "finish_reason": None,
                }
            ],
        }
        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")
    async for chunk in iterator:
        yield chunk


async def _prepend_responses_model_notice_stream(
    iterator: AsyncIterator[bytes], notice: str | None
) -> AsyncIterator[bytes]:
    """Prefix the first Responses text delta while preserving valid SSE ordering."""
    if not notice:
        async for chunk in iterator:
            yield chunk
        return
    buffer = b""
    injected = False
    async for chunk in iterator:
        buffer += chunk.replace(b"\r\n", b"\n")
        while b"\n\n" in buffer:
            block, buffer = buffer.split(b"\n\n", 1)
            lines = block.splitlines()
            data_indexes = [index for index, line in enumerate(lines) if line.startswith(b"data:")]
            if not injected and data_indexes:
                raw = b"\n".join(lines[index][5:].strip() for index in data_indexes)
                try:
                    event = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    event = None
                if isinstance(event, dict) and event.get("type") == "response.output_text.delta":
                    delta = event.get("delta")
                    event["delta"] = notice + (delta if isinstance(delta, str) else "")
                    first = data_indexes[0]
                    lines[first] = b"data: " + json.dumps(event, ensure_ascii=False).encode("utf-8")
                    for index in reversed(data_indexes[1:]):
                        del lines[index]
                    injected = True
                elif isinstance(event, dict) and event.get("type") == "response.completed":
                    response = event.get("response")
                    if isinstance(response, dict):
                        _inject_model_notice(response, "responses", notice)
                        first = data_indexes[0]
                        lines[first] = b"data: " + json.dumps(event, ensure_ascii=False).encode("utf-8")
                        for index in reversed(data_indexes[1:]):
                            del lines[index]
                        injected = True
            yield b"\n".join(lines) + b"\n\n"
    if buffer:
        yield buffer


def _route_headers(decision: RouteDecision, actual: Any | None = None) -> dict[str, str]:
    alias = actual.model_alias if actual is not None else decision.model_alias
    effort = actual.reasoning_effort if actual is not None else decision.reasoning_effort
    model = actual.upstream_model if actual is not None else decision.upstream_model
    fallback = actual is not None and (alias != decision.model_alias or effort != decision.reasoning_effort)
    selected = next(
        (
            c for c in decision.candidate_scores
            if c.model_alias == alias and c.reasoning_effort == effort
        ),
        None,
    )
    headers = {
        "X-AMG-Model-Alias": alias,
        "X-AMG-Upstream-Model": model,
        "X-AMG-Reasoning-Effort": effort,
        "X-AMG-Task-Level": str(decision.level),
        "X-AMG-Selection-Mode": decision.selection_mode,
        "X-AMG-Fallback-Used": "true" if fallback else "false",
    }
    if selected is not None:
        headers["X-AMG-Estimated-Cost-USD"] = f"{selected.estimated_cost_usd:.6f}"
        headers["X-AMG-Estimated-Cost-Upper-USD"] = f"{selected.estimated_cost_upper_usd:.6f}"
    return headers


def _response_route_ttl() -> int:
    return int(settings.runtime.get("response_route_ttl_seconds", 7 * 24 * 3600))


def _usage_total_tokens(value: Any) -> int | None:
    if not isinstance(value, dict):
        return None
    usage = value.get("usage")
    if isinstance(usage, dict):
        total = usage.get("total_tokens")
        if isinstance(total, int) and total >= 0:
            return total
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        if isinstance(input_tokens, int) and isinstance(output_tokens, int):
            return max(0, input_tokens + output_tokens)
    nested = value.get("response")
    if isinstance(nested, dict):
        return _usage_total_tokens(nested)
    return None


def _response_id(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    nested = value.get("response")
    if isinstance(nested, dict) and isinstance(nested.get("id"), str):
        return nested["id"]
    response_id = value.get("id")
    if isinstance(response_id, str) and response_id.startswith("resp_"):
        return response_id
    return None


def _route_state(decision: RouteDecision, actual: Any, chain_tokens: int | None = None) -> dict[str, Any]:
    selected = next(
        (
            item for item in decision.candidate_scores
            if item.model_alias == actual.model_alias
            and item.reasoning_effort == actual.reasoning_effort
        ),
        None,
    )
    estimated = decision.assessment.estimated_input_tokens
    if selected is not None:
        estimated += selected.reserved_output_tokens
    return {
        "model_alias": actual.model_alias,
        "reasoning_effort": actual.reasoning_effort,
        "provider": actual.provider,
        "upstream_model": actual.upstream_model,
        "chain_tokens": max(0, int(max(estimated, chain_tokens or 0))),
        "task_level": decision.level,
        "saved_at": time.time(),
    }


def _remember_response_route(
    response_id: str | None,
    principal: Principal,
    decision: RouteDecision,
    actual: Any,
    chain_tokens: int | None = None,
) -> bool:
    if not response_id:
        return False
    try:
        pending_store.save_response_route(
            response_id=response_id,
            owner=principal.owner_id,
            state=_route_state(decision, actual, chain_tokens),
            expires_at=time.time() + _response_route_ttl(),
        )
        return True
    except Exception as exc:
        # The upstream already completed. Do not turn a successful model response
        # into a 500 that could trigger duplicate execution on client retry.
        logger.error(
            "Failed to persist previous-response route; current response is still returned: %s",
            type(exc).__name__,
            extra={"principal": principal.name, "route": f"{actual.model_alias}@{actual.reasoning_effort}"},
        )
        return False


async def _capture_response_route_stream(
    iterator: AsyncIterator[bytes],
    principal: Principal,
    decision: RouteDecision,
    actual: Any,
    outcome: StreamOutcome,
) -> AsyncIterator[bytes]:
    """Capture a Responses ID, but persist it only after a clean stream completion."""
    buffer = b""
    response_id: str | None = None
    last_tokens: int | None = None
    async for chunk in iterator:
        buffer += chunk
        buffer = buffer.replace(b"\r\n", b"\n")
        if len(buffer) > 1_048_576:
            buffer = buffer[-65_536:]
        while b"\n\n" in buffer:
            block, buffer = buffer.split(b"\n\n", 1)
            data_lines = [line[5:].strip() for line in block.splitlines() if line.startswith(b"data:")]
            if not data_lines:
                continue
            raw = b"\n".join(data_lines)
            if raw == b"[DONE]":
                continue
            try:
                event = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            found_id = _response_id(event)
            if found_id:
                response_id = found_id
            tokens = _usage_total_tokens(event)
            if tokens is not None:
                last_tokens = tokens
        yield chunk
    if outcome.normal_completion and not outcome.failed and not outcome.cancelled:
        _remember_response_route(response_id, principal, decision, actual, last_tokens)

def _conversation_affinity(
    requested_model: str,
    payload: dict[str, Any],
    principal: Principal,
    options: dict[str, Any],
) -> tuple[str, dict[str, Any] | None]:
    previous_id = payload.get("previous_response_id")
    if not isinstance(previous_id, str) or not previous_id:
        return requested_model, None
    try:
        state = pending_store.get_response_route(previous_id, principal.owner_id)
    except PendingForbidden as exc:
        raise HTTPException(403, str(exc)) from exc
    except PendingStoreError as exc:
        raise HTTPException(409, str(exc)) from exc

    allow_unknown = bool(options.get("allow_unknown_previous_response_id", False))
    unknown_policy = str(settings.runtime.get("unknown_previous_response_policy", "reject"))
    if state is None:
        if allow_unknown or unknown_policy == "allow":
            return requested_model, None
        raise HTTPException(
            409,
            "Unknown previous_response_id. To prevent cross-provider/model state corruption, "
            "start a new chain without previous_response_id or explicitly set amg.allow_unknown_previous_response_id=true.",
        )

    sticky = f"{state['model_alias']}@{state['reasoning_effort']}"
    alias, effort, mode = parse_model_spec(requested_model)
    allow_change = bool(options.get("allow_previous_response_route_change", False))
    if mode == "auto":
        return sticky, state
    same_alias = alias == state["model_alias"]
    same_effort = effort is None or effort == state["reasoning_effort"]
    if same_alias and same_effort:
        return sticky, state
    if allow_change:
        return requested_model, state
    raise HTTPException(
        409,
        f"previous_response_id is pinned to {sticky}; changing model/provider may invalidate state. "
        "Start a new chain or explicitly set amg.allow_previous_response_route_change=true.",
    )


def save_pending(api: str, payload: dict[str, Any], decision: RouteDecision, principal: Principal) -> str:
    request_id = "amg_" + uuid.uuid4().hex
    expires = int(settings.router.get("confirmation", {}).get("expires_seconds", 900))
    try:
        pending_store.save(
            request_id=request_id,
            owner=principal.owner_id,
            api=api,
            payload=payload,
            decision=decision,
            expires_at=time.time() + expires,
        )
    except Exception as exc:
        logger.error("Unable to persist confirmation request: %s", type(exc).__name__)
        raise HTTPException(503, "Unable to persist confirmation request safely") from exc
    return request_id


def _confirmation_text(request_id: str, decision: RouteDecision) -> str:
    why = "；".join(decision.confirmation_reasons)
    cost = decision.candidate_scores[0].estimated_cost_usd if decision.candidate_scores else 0.0
    upper = decision.candidate_scores[0].estimated_cost_upper_usd if decision.candidate_scores else cost
    return (
        f"该请求已暂停。任务判定为 L{decision.level}，置信度 {decision.confidence:.2f}；"
        f"推荐 {decision.model_alias}@{decision.reasoning_effort}，估算费用约 ${cost:.4f}，保守上界 ${upper:.4f}。原因：{why}。\n\n"
        f"回复“确认 {request_id}”执行推荐方案；回复“降级 {request_id}”尝试低成本范围；"
        f"回复“使用 balanced@high {request_id}”手动指定；回复“取消 {request_id}”取消。"
    )


def confirmation_json(request_id: str, decision: RouteDecision, api: str) -> dict[str, Any]:
    text = _confirmation_text(request_id, decision)
    router = {
        "status": "confirmation_required",
        "request_id": request_id,
        "decision": decision.model_dump(mode="json"),
    }
    if api == "chat":
        return {
            "id": request_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "auto",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }],
            "router": router,
        }
    return {
        "id": request_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": "auto",
        "output": [{
            "id": "msg_" + uuid.uuid4().hex,
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }],
        "output_text": text,
        "router": router,
    }


async def _chat_confirmation_stream(request_id: str, decision: RouteDecision) -> AsyncIterator[bytes]:
    text = _confirmation_text(request_id, decision)
    base = {
        "id": request_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": "auto",
    }
    items = [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]},
        {
            **base,
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
            "router": {"status": "confirmation_required", "request_id": request_id},
        },
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    for item in items:
        yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n".encode("utf-8")
    yield b"data: [DONE]\n\n"


async def _responses_confirmation_stream(request_id: str, decision: RouteDecision) -> AsyncIterator[bytes]:
    text = _confirmation_text(request_id, decision)
    message_id = "msg_" + uuid.uuid4().hex
    base_response = {
        "id": request_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "in_progress",
        "model": "auto",
        "output": [],
    }
    message_item = {"id": message_id, "type": "message", "role": "assistant", "status": "in_progress", "content": []}
    part = {"type": "output_text", "text": "", "annotations": []}
    completed_part = {"type": "output_text", "text": text, "annotations": []}
    completed_item = {**message_item, "status": "completed", "content": [completed_part]}
    completed_response = {**base_response, "status": "completed", "output": [completed_item], "output_text": text}
    events = [
        ("response.created", {"type": "response.created", "sequence_number": 0, "response": base_response}),
        ("response.output_item.added", {"type": "response.output_item.added", "sequence_number": 1, "output_index": 0, "item": message_item}),
        ("response.content_part.added", {"type": "response.content_part.added", "sequence_number": 2, "item_id": message_id, "output_index": 0, "content_index": 0, "part": part}),
        ("response.output_text.delta", {"type": "response.output_text.delta", "sequence_number": 3, "item_id": message_id, "output_index": 0, "content_index": 0, "delta": text}),
        ("response.output_text.done", {"type": "response.output_text.done", "sequence_number": 4, "item_id": message_id, "output_index": 0, "content_index": 0, "text": text}),
        ("response.content_part.done", {"type": "response.content_part.done", "sequence_number": 5, "item_id": message_id, "output_index": 0, "content_index": 0, "part": completed_part}),
        ("response.output_item.done", {"type": "response.output_item.done", "sequence_number": 6, "output_index": 0, "item": completed_item}),
        ("response.completed", {"type": "response.completed", "sequence_number": 7, "response": completed_response, "router": {"status": "confirmation_required", "request_id": request_id}}),
    ]
    for event_name, data in events:
        yield f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


async def _completed_media_stream(api: str, result: dict[str, Any]) -> AsyncIterator[bytes]:
    """Emit a completed native media result through the caller's streaming protocol."""
    if api == "responses":
        event = {"type": "response.completed", "sequence_number": 0, "response": result}
        yield f"event: response.completed\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")
        return
    choice = (result.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    base = {
        "id": result.get("id", "chatcmpl_" + uuid.uuid4().hex),
        "object": "chat.completion.chunk",
        "created": result.get("created", int(time.time())),
        "model": result.get("model", "auto"),
    }
    first = {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}
    content = {**base, "choices": [{"index": 0, "delta": {"content": message.get("content", "")}, "finish_reason": None}]}
    done = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason", "stop")}]}
    for item in (first, content, done):
        yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n".encode("utf-8")
    yield b"data: [DONE]\n\n"


def _parse_confirmation_command(text: str) -> tuple[str, str, str | None] | None:
    value = text.strip()
    patterns = [
        (r"^(?:确认|approve)\s+(amg_[0-9a-f]+)\s*$", "approve"),
        (r"^(?:降级|downgrade)\s+(amg_[0-9a-f]+)\s*$", "downgrade"),
        (r"^(?:取消|cancel)\s+(amg_[0-9a-f]+)\s*$", "cancel"),
    ]
    for pattern, action in patterns:
        match = re.match(pattern, value, flags=re.I)
        if match:
            return action, match.group(1), None
    match = re.match(
        r"^(?:使用|use)\s+([A-Za-z0-9_.:-]+(?:@(none|minimal|low|medium|high|xhigh|max))?)\s+(amg_[0-9a-f]+)\s*$",
        value,
        flags=re.I,
    )
    if match:
        return "approve", match.group(3), match.group(1)
    return None


def _actual_decision(original: RouteDecision, candidate: Any) -> dict[str, Any]:
    trace = original.model_dump(mode="json")
    trace["actual_model_alias"] = candidate.model_alias
    trace["actual_upstream_model"] = candidate.upstream_model
    trace["actual_reasoning_effort"] = candidate.reasoning_effort
    trace["fallback_used"] = (
        candidate.model_alias != original.model_alias
        or candidate.reasoning_effort != original.reasoning_effort
    )
    return trace


async def _pending_heartbeat(request_id: str, owner: str) -> None:
    interval = max(10, min(60, int(settings.router.get("confirmation", {}).get("stale_claim_seconds", 120)) // 3))
    while True:
        await asyncio.sleep(interval)
        try:
            if not pending_store.touch(request_id, owner):
                return
        except Exception as exc:
            # Storage health is reported separately. A heartbeat failure must not
            # mask the upstream task result or crash the request handler.
            logger.error(
                "Confirmation lease heartbeat failed: %s",
                type(exc).__name__,
                extra={"request_id": request_id},
            )
            return


async def _complete_after_execution(request_id: str, owner: str) -> bool:
    """Persist a completed terminal state without masking the real upstream result."""
    for attempt, delay in enumerate((0.0, 0.05, 0.20), start=1):
        if delay:
            await asyncio.sleep(delay)
        try:
            pending_store.complete(request_id, owner)
            return True
        except PendingTerminal as exc:
            if exc.state == "completed":
                return True
            logger.critical(
                "Confirmation reached unexpected terminal state after execution: %s",
                exc.state,
                extra={"request_id": request_id},
            )
            return False
        except Exception as exc:
            if attempt == 3:
                logger.critical(
                    "Executed confirmation could not be marked completed after retries: %s",
                    type(exc).__name__,
                    extra={"request_id": request_id},
                )
    return False


def _uncertain_http_exception(exc: BaseException) -> bool:
    if not isinstance(exc, HTTPException) or not isinstance(exc.detail, dict):
        return False
    return str(exc.detail.get("type", "")) == "upstream_state_uncertain"


class ConfirmationStreamFinalizer:
    """Finalize confirmation state and resources exactly once."""

    def __init__(
        self,
        *,
        request_id: str,
        owner: str,
        stream: ManagedUpstreamStream,
        outcome: StreamOutcome,
        heartbeat: asyncio.Task[Any],
    ) -> None:
        self.request_id = request_id
        self.owner = owner
        self.stream = stream
        self.outcome = outcome
        self.heartbeat = heartbeat
        self._lock = asyncio.Lock()
        self._finalized = False

    async def _stop_heartbeat(self) -> None:
        if not self.heartbeat.done():
            self.heartbeat.cancel()
        try:
            await self.heartbeat
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.error(
                "Confirmation heartbeat task ended with an error: %s",
                type(exc).__name__,
                extra={"request_id": self.request_id},
            )

    async def finalize(self, *, iteration_completed: bool, reason: str | None = None) -> None:
        async with self._lock:
            if self._finalized:
                return
            self._finalized = True
        try:
            clean = (
                iteration_completed
                and self.outcome.normal_completion
                and not self.outcome.failed
                and not self.outcome.cancelled
            )
            if clean:
                await _complete_after_execution(self.request_id, self.owner)
            else:
                message = reason or self.outcome.error or "confirmed stream ended without a clean completion"
                try:
                    pending_store.mark_uncertain(self.request_id, self.owner, message)
                except PendingTerminal as exc:
                    if exc.state != "uncertain":
                        logger.critical(
                            "Confirmation stream reached unexpected terminal state: %s",
                            exc.state,
                            extra={"request_id": self.request_id},
                        )
                except Exception as exc:
                    logger.critical(
                        "Could not mark confirmation stream uncertain: %s",
                        type(exc).__name__,
                        extra={"request_id": self.request_id},
                    )
        finally:
            await self._stop_heartbeat()

    async def abort_if_unfinished(self) -> None:
        try:
            await self.stream.aclose()
        finally:
            await self.finalize(iteration_completed=False, reason="client disconnected before stream completion")


async def _finalize_confirmed_stream(
    iterator: AsyncIterator[bytes],
    finalizer: ConfirmationStreamFinalizer,
) -> AsyncIterator[bytes]:
    completed_iteration = False
    try:
        async for chunk in iterator:
            yield chunk
        completed_iteration = True
    except asyncio.CancelledError:
        await finalizer.finalize(iteration_completed=False, reason="client disconnected during dispatched stream")
        raise
    except Exception as stream_exc:
        await finalizer.finalize(
            iteration_completed=False,
            reason=f"stream failed after dispatch: {type(stream_exc).__name__}",
        )
        raise
    finally:
        if completed_iteration:
            await finalizer.finalize(iteration_completed=True)

async def _execute_claimed(
    item: dict[str, Any],
    action: str,
    principal: Principal,
    selected_model: str | None = None,
    selected_effort: str | None = None,
    preserve_stream: bool = False,
):
    request_id = item["request_id"]
    owner = principal.owner_id
    if action == "cancel":
        try:
            pending_store.cancel(request_id, owner)
        except PendingTerminal as exc:
            if exc.state == "cancelled":
                return {"status": "cancelled", "request_id": request_id}
            raise HTTPException(409, str(exc)) from exc
        except Exception as exc:
            try:
                pending_store.release(request_id, owner, error="cancel persistence failure")
            except Exception as release_exc:
                logger.error(
                    "Failed to release confirmation after cancel error: %s",
                    type(release_exc).__name__,
                    extra={"request_id": request_id},
                )
            raise HTTPException(503, "Unable to cancel confirmation while the store is unavailable") from exc
        return {"status": "cancelled", "request_id": request_id}

    heartbeat = asyncio.create_task(_pending_heartbeat(request_id, owner))
    dispatched = False
    failure_finalized = False
    stream_returned = False

    def mark_dispatched() -> None:
        nonlocal dispatched
        if not dispatched:
            pending_store.mark_dispatched(request_id, owner)
            dispatched = True

    try:
        original = RouteDecision.model_validate(item["decision"])
        endpoint = "chat_completions" if item["api"] == "chat" else "responses"
        current_options = {"_require_available_provider": True}
        if selected_model:
            if selected_effort and "@" not in selected_model:
                selected_model = f"{selected_model}@{selected_effort}"
            decision = select_route(selected_model, original.assessment, endpoint, current_options)
        elif selected_effort:
            decision = select_route(
                f"{original.model_alias}@{selected_effort}", original.assessment, endpoint, current_options
            )
        elif action == "downgrade":
            decision = select_route("auto:cheap", original.assessment, endpoint, current_options)
            unsafe_reasons = [
                reason
                for reason in decision.confirmation_reasons
                if "安全门槛" in reason or "能力不足" in reason or "没有安全候选" in reason
            ]
            if unsafe_reasons:
                raise HTTPException(
                    409,
                    "低成本范围没有达到当前任务安全门槛的模型。请确认推荐模型，或明确指定 model@effort。",
                )
        else:
            decision = select_route(
                f"{original.model_alias}@{original.reasoning_effort}",
                original.assessment,
                endpoint,
                current_options,
            )

        decision.requires_confirmation = False
        decision.confirmation_reasons = []
        path = "/v1/chat/completions" if item["api"] == "chat" else "/v1/responses"
        payload = dict(item["payload"])

        if preserve_stream and payload.get("stream"):
            try:
                stream, actual, outcome = await prepare_stream(
                    path,
                    payload,
                    decision,
                    safety_identifier=principal.owner_id,
                    on_dispatch=mark_dispatched,
                )
            except Exception as exc:
                if dispatched and _uncertain_http_exception(exc):
                    pending_store.mark_uncertain(
                        request_id, owner, f"stream setup failed after dispatch: {type(exc).__name__}"
                    )
                elif dispatched:
                    pending_store.safe_retry(
                        request_id, owner, error=f"safe stream setup failure: {type(exc).__name__}"
                    )
                else:
                    pending_store.release(
                        request_id, owner, error=f"pre-dispatch stream setup failure: {type(exc).__name__}"
                    )
                failure_finalized = True
                raise
            iterator: AsyncIterator[bytes] = stream
            requested_model = str(item.get("payload", {}).get("model", "auto"))
            notice = _model_notice(item.get("payload", {}), requested_model, actual)
            if item["api"] == "responses":
                iterator = _capture_response_route_stream(
                    iterator, principal, decision, actual, outcome
                )
                iterator = _prepend_responses_model_notice_stream(iterator, notice)
            else:
                iterator = _prepend_chat_model_notice_stream(iterator, notice, actual)
            finalizer = ConfirmationStreamFinalizer(
                request_id=request_id,
                owner=owner,
                stream=stream,
                outcome=outcome,
                heartbeat=heartbeat,
            )
            iterator = _finalize_confirmed_stream(iterator, finalizer)
            stream_returned = True
            return StreamingResponse(
                iterator,
                media_type="text/event-stream",
                headers=_route_headers(decision, actual),
                background=BackgroundTask(finalizer.abort_if_unfinished),
            )

        payload["stream"] = False
        try:
            result, actual = await proxy_json(
                path,
                payload,
                decision,
                safety_identifier=principal.owner_id,
                on_dispatch=mark_dispatched,
            )
        except Exception as exc:
            if dispatched and _uncertain_http_exception(exc):
                pending_store.mark_uncertain(
                    request_id, owner, f"request failed after dispatch: {type(exc).__name__}"
                )
            elif dispatched:
                pending_store.safe_retry(
                    request_id, owner, error=f"safe upstream failure: {type(exc).__name__}"
                )
            else:
                pending_store.release(
                    request_id, owner, error=f"pre-dispatch upstream failure: {type(exc).__name__}"
                )
            failure_finalized = True
            raise

        if item["api"] == "responses":
            _remember_response_route(
                _response_id(result), principal, decision, actual, _usage_total_tokens(result)
            )
        requested_model = str(item.get("payload", {}).get("model", "auto"))
        notice = _model_notice(item.get("payload", {}), requested_model, actual)
        _inject_model_notice(result, item["api"], notice)
        if bool(settings.runtime.get("expose_route_field", False)):
            field_name = str(settings.runtime.get("route_field_name", "amg_router"))
            result[field_name] = _actual_decision(decision, actual)
        await _complete_after_execution(request_id, owner)
        return JSONResponse(result, headers=_route_headers(decision, actual))
    except Exception as exc:
        if not failure_finalized:
            try:
                if dispatched:
                    pending_store.mark_uncertain(request_id, owner, f"unexpected failure after dispatch: {type(exc).__name__}")
                else:
                    pending_store.release(request_id, owner, error=f"pre-dispatch failure: {type(exc).__name__}")
            except Exception as release_exc:
                logger.error(
                    "Failed to finalize confirmation after execution error: %s",
                    type(release_exc).__name__,
                    extra={"request_id": request_id},
                )
        raise
    finally:
        if not stream_returned:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
            except Exception as heartbeat_exc:
                logger.error(
                    "Confirmation heartbeat task ended with an error: %s",
                    type(heartbeat_exc).__name__,
                    extra={"request_id": request_id},
                )


async def _consume_command(text: str, preserve_stream: bool, principal: Principal):
    parsed = _parse_confirmation_command(text)
    if not parsed:
        return None
    action, request_id, selected_model = parsed
    try:
        item = pending_store.claim(request_id, principal.owner_id)
    except PendingNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except PendingForbidden as exc:
        raise HTTPException(403, str(exc)) from exc
    except PendingBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    except PendingTerminal as exc:
        raise HTTPException(409, str(exc)) from exc
    except PendingStoreError as exc:
        raise HTTPException(500, str(exc)) from exc
    except Exception as exc:
        logger.error("Confirmation store unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "Confirmation store is temporarily unavailable") from exc
    return await _execute_claimed(
        item,
        action,
        principal,
        selected_model=selected_model,
        preserve_stream=preserve_stream,
    )


@app.get("/health")
def health():
    # Keep the unauthenticated liveness response deliberately minimal. Detailed
    # configuration and readiness information is available from authenticated
    # /ready and administrator endpoints.
    return {"status": "ok", "version": app.version}


@app.get("/v1/media/{filename}")
def generated_media(filename: str):
    # URLs contain an unguessable 128-bit identifier; no directory listing is exposed.
    if not re.fullmatch(r"[0-9a-f]{32}\.(?:png|jpg|jpeg|webp|gif|mp4|webm|mp3|wav|m4a)", filename, re.I):
        raise HTTPException(404, "Media not found")
    configured = str(settings.runtime.get("generated_media_dir", "")).strip()
    root = settings.path.parent.parent
    directory = Path(configured) if configured else root / "data" / "generated_media"
    target = directory / filename
    if not target.is_file():
        raise HTTPException(404, "Media not found")
    return FileResponse(target, headers={"Cache-Control": "private, max-age=86400"})


@app.get("/ready")
def ready(authorization: str | None = Header(default=None)):
    principal = _principal(authorization)
    provider_keys = {name: provider_available(name) for name in settings.providers}
    selectable = [name for name, cfg in settings.models.items() if cfg.get("selectable", True)]
    available = [name for name in selectable if provider_keys.get(settings.models[name]["provider"], False)]
    default_profile = str(settings.router.get("default_profile", "balanced"))
    default_aliases = [
        name
        for name in settings.profiles.get(default_profile, {}).get("models", [])
        if name in settings.models and settings.models[name].get("selectable", True)
    ]
    default_available = [
        name for name in default_aliases if provider_keys.get(settings.models[name]["provider"], False)
    ]
    payload = {
        "status": "ready" if default_available else "not_ready",
        "gateway_auth_configured": bool(configured_keys()),
        "authenticated_as": principal.name,
        "authenticated_role": principal.role,
        "provider_credentials_present": provider_keys,
        "selectable_models": selectable,
        "available_models": available,
        "default_profile": default_profile,
        "default_profile_models": default_aliases,
        "default_profile_available_models": default_available,
        "note": "Credential/config readiness only; use scripts/doctor.py --online for upstream network/catalog checks.",
        "pending_confirmations": pending_store.count(),
        "remembered_response_routes": pending_store.response_route_count(),
        "config_path": str(settings.path),
    }
    if principal.is_admin:
        payload["configured_gateway_key_names"] = list(configured_keys())
        payload["configured_gateway_key_roles"] = configured_key_roles()
    if not default_available:
        return JSONResponse(status_code=503, content=payload)
    return payload


def _available_model_aliases() -> list[str]:
    return [
        alias
        for alias, cfg in settings.models.items()
        if cfg.get("selectable", True)
        and cfg.get("conversation_executable", True)
        and provider_available(str(cfg["provider"]))
    ]


@app.get("/v1/models")
def models(authorization: str | None = Header(default=None)):
    _principal(authorization)
    mode = str(settings.runtime.get("model_catalog_mode", "compact"))
    profile_order = ("cheap", "balanced", "quality", "frontier-only")
    auto_aliases = ["auto"] + [
        f"auto-{profile_name}"
        for profile_name in profile_order
        if profile_name in settings.profiles
    ]
    if mode == "minimal":
        # Desktop pickers should expose only routing entry points. Internal
        # provider/model aliases remain available to the selector, not users.
        return {
            "object": "list",
            "data": [{"id": value, "object": "model", "owned_by": "auto-model-gateway"} for value in auto_aliases],
        }
    if mode == "full":
        # Show every directly addressable concrete alias exactly once, without
        # multiplying the picker with per-effort variants.
        aliases = list(dict.fromkeys([*auto_aliases, *_available_model_aliases()]))
        return {
            "object": "list",
            "data": [{"id": value, "object": "model", "owned_by": "auto-model-gateway"} for value in aliases],
        }

    available_aliases = set(_available_model_aliases())
    aliases: list[str] = ["auto"]
    common_efforts = {"none", "low", "medium", "high", "max"}

    default_profile = str(settings.router.get("default_profile", "balanced"))
    default_models = [
        alias for alias in settings.profiles.get(default_profile, {}).get("models", []) if alias in available_aliases
    ]
    default_efforts = {
        effort
        for model_alias in default_models
        for effort in settings.models.get(model_alias, {}).get("supported_efforts", [])
    }
    if mode == "expanded":
        aliases.extend(f"auto@{effort}" for effort in EFFORT_ORDER if effort in default_efforts)
    elif mode == "compact":
        aliases.extend(f"auto@{effort}" for effort in EFFORT_ORDER if effort in default_efforts and effort in common_efforts)

    for profile_name, profile_cfg in settings.profiles.items():
        profile_models = [alias for alias in profile_cfg.get("models", []) if alias in available_aliases]
        if not profile_models:
            continue
        profile_efforts = {
            effort
            for model_alias in profile_models
            for effort in settings.models.get(model_alias, {}).get("supported_efforts", [])
        }
        prefixes = (f"auto:{profile_name}", f"auto-{profile_name}") if mode == "expanded" else (f"auto-{profile_name}",)
        for prefix in prefixes:
            aliases.append(prefix)
            if mode == "expanded":
                aliases.extend(f"{prefix}@{effort}" for effort in EFFORT_ORDER if effort in profile_efforts)
            elif mode == "compact":
                aliases.extend(
                    f"{prefix}@{effort}"
                    for effort in EFFORT_ORDER
                    if effort in profile_efforts and effort in common_efforts
                )

    for alias in settings.models:
        if alias not in available_aliases:
            continue
        cfg = settings.models[alias]
        aliases.append(alias)
        if mode == "expanded":
            aliases.extend(f"{alias}@{effort}" for effort in cfg.get("supported_efforts", []))
        elif mode == "compact":
            # Keep the default and common manual overrides without flooding desktop pickers.
            efforts = set(cfg.get("supported_efforts", []))
            default_effort = str(cfg.get("default_effort", "none"))
            selected_efforts = {default_effort, "none", "medium", "high", "max"} & efforts
            aliases.extend(f"{alias}@{effort}" for effort in EFFORT_ORDER if effort in selected_efforts)

    aliases = list(dict.fromkeys(aliases))
    return {
        "object": "list",
        "data": [{"id": value, "object": "model", "owned_by": "auto-model-gateway"} for value in aliases],
    }


@app.post("/v1/router/classify")
async def classify_endpoint(body: dict[str, Any], authorization: str | None = Header(default=None)):
    principal = _principal(authorization)
    api = "chat" if "messages" in body else "responses"
    try:
        validated = ChatRequest.model_validate(body) if api == "chat" else ResponseRequest.model_validate(body)
    except ValidationError as exc:
        raise HTTPException(
            422,
            detail={
                "message": "Invalid request payload",
                "type": "invalid_request_error",
                "code": "validation_error",
                "details": _serializable_validation_errors(exc),
            },
        ) from exc
    body = validated.model_dump(exclude_none=True)
    model = validated.model
    options = _routing_options(body)
    prior_state = None
    if api == "responses":
        model, prior_state = _conversation_affinity(model, body, principal, options)
    try:
        decision = await resolve_route(model, body, api, options, prior_state=prior_state)
    except RouteUnavailableError as exc:
        raise HTTPException(503, str(exc), headers={"Retry-After": "5"}) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return decision.model_dump(mode="json")


@app.post("/v1/router/reload")
async def reload_config(authorization: str | None = Header(default=None)):
    _admin_principal(authorization)
    try:
        settings.reload()
    except Exception as exc:
        raise HTTPException(400, f"Configuration reload failed: {exc}") from exc
    from .providers import reload_runtime
    from .llm_classifier import reload_classifier_runtime
    reload_runtime()
    reload_classifier_runtime()
    return {
        "status": "reloaded",
        "config_path": str(settings.path),
        "runtime_reloaded": True,
        "note": "Existing HTTP client pools are retained so active streams are not interrupted; restart to apply pool/timeout changes.",
    }


@app.get("/v1/router/circuits")
async def circuit_status(authorization: str | None = Header(default=None)):
    _admin_principal(authorization)
    return {"circuits": await circuits.snapshot()}


@app.post("/v1/router/circuits/reset")
async def reset_circuits(body: dict[str, Any] | None = None, authorization: str | None = Header(default=None)):
    _admin_principal(authorization)
    key = None if body is None else body.get("key")
    if key is not None and not isinstance(key, str):
        raise HTTPException(400, "key must be a string")
    await circuits.reset(key)
    return {"status": "reset", "key": key}


@app.get("/v1/router/confirmations/{request_id}")
def confirmation_status(request_id: str, authorization: str | None = Header(default=None)):
    principal = _principal(authorization)
    try:
        return pending_store.status(request_id, principal.owner_id, allow_admin=principal.is_admin)
    except PendingNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except PendingForbidden as exc:
        raise HTTPException(403, str(exc)) from exc
    except PendingStoreError as exc:
        raise HTTPException(503, "Confirmation store is temporarily unavailable") from exc


async def _handle_request(
    req: ChatRequest | ResponseRequest,
    api: str,
    authorization: str | None,
):
    principal = _principal(authorization)
    payload = req.model_dump(exclude_none=True)
    if api == "responses" and bool(payload.get("background")):
        raise HTTPException(
            400,
            detail={
                "message": "Responses background mode is not supported by this gateway because the full retrieve/cancel lifecycle is not implemented.",
                "type": "invalid_request_error",
                "code": "background_not_supported",
            },
        )
    ctx = extract_request_context(payload, api)
    command_result = await _consume_command(ctx.primary_text, preserve_stream=req.stream, principal=principal)
    if command_result is not None:
        return command_result

    route_options = _routing_options(payload)
    route_options["_require_available_provider"] = True
    route_model = req.model
    notice_payload = payload
    prior_state = None
    if api == "responses":
        route_model, prior_state = _conversation_affinity(
            route_model, payload, principal, route_options
        )
    try:
        decision = await resolve_route(
            route_model, payload, api, route_options, prior_state=prior_state
        )
    except RouteUnavailableError as exc:
        status = 409 if prior_state is not None else 503
        headers = None if prior_state is not None else {"Retry-After": "5"}
        raise HTTPException(status, str(exc), headers=headers) from exc
    except ValueError as exc:
        status = 409 if prior_state is not None else 400
        raise HTTPException(status, str(exc)) from exc

    payload = _upstream_payload(payload)
    if decision.requires_confirmation:
        request_id = save_pending(api, payload, decision, principal)
        headers = _route_headers(decision)
        if req.stream:
            iterator = _chat_confirmation_stream(request_id, decision) if api == "chat" else _responses_confirmation_stream(request_id, decision)
            return StreamingResponse(iterator, media_type="text/event-stream", headers=headers)
        return JSONResponse(confirmation_json(request_id, decision, api), headers=headers)

    path = "/v1/chat/completions" if api == "chat" else "/v1/responses"
    if decision.assessment.output_modality != "text":
        result, actual = await proxy_json(
            path, payload, decision, safety_identifier=principal.owner_id
        )
        notice = _model_notice(notice_payload, req.model, actual)
        _inject_model_notice(result, api, notice)
        if bool(settings.runtime.get("expose_route_field", False)):
            field_name = str(settings.runtime.get("route_field_name", "amg_router"))
            result[field_name] = _actual_decision(decision, actual)
        headers = _route_headers(decision, actual)
        if req.stream:
            return StreamingResponse(
                _completed_media_stream(api, result),
                media_type="text/event-stream",
                headers=headers,
            )
        return JSONResponse(result, headers=headers)
    if req.stream:
        stream, actual, outcome = await prepare_stream(
            path, payload, decision, safety_identifier=principal.owner_id
        )
        iterator: AsyncIterator[bytes] = stream
        notice = _model_notice(notice_payload, req.model, actual)
        if api == "responses":
            iterator = _capture_response_route_stream(
                iterator, principal, decision, actual, outcome
            )
            iterator = _prepend_responses_model_notice_stream(iterator, notice)
        else:
            iterator = _prepend_chat_model_notice_stream(iterator, notice, actual)
        return StreamingResponse(
            iterator,
            media_type="text/event-stream",
            headers=_route_headers(decision, actual),
            background=BackgroundTask(stream.aclose),
        )

    result, actual = await proxy_json(
        path, payload, decision, safety_identifier=principal.owner_id
    )
    notice = _model_notice(notice_payload, req.model, actual)
    _inject_model_notice(result, api, notice)
    if api == "responses":
        _remember_response_route(
            _response_id(result), principal, decision, actual, _usage_total_tokens(result)
        )
    if bool(settings.runtime.get("expose_route_field", False)):
        field_name = str(settings.runtime.get("route_field_name", "amg_router"))
        result[field_name] = _actual_decision(decision, actual)
    return JSONResponse(result, headers=_route_headers(decision, actual))


@app.post("/v1/chat/completions")
async def chat(req: ChatRequest, authorization: str | None = Header(default=None)):
    return await _handle_request(req, "chat", authorization)


@app.post("/v1/responses")
async def responses(req: ResponseRequest, authorization: str | None = Header(default=None)):
    return await _handle_request(req, "responses", authorization)


@app.post("/v1/messages")
async def anthropic_messages(
    req: AnthropicRequest,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    anthropic_version: str | None = Header(default=None),
):
    """Anthropic Messages adapter for Claude Code and compatible clients."""
    del anthropic_version  # Accepted for wire compatibility; behavior is version-stable here.
    gateway_auth = authorization or (f"Bearer {x_api_key}" if x_api_key else None)
    chat_request = ChatRequest.model_validate(anthropic_to_chat(req.model_dump(exclude_none=True)))
    response = await _handle_request(chat_request, "chat", gateway_auth)
    if isinstance(response, StreamingResponse):
        headers = dict(response.headers)
        headers.pop("content-length", None)
        headers.pop("content-type", None)
        return StreamingResponse(
            chat_stream_to_anthropic(response.body_iterator),
            media_type="text/event-stream",
            headers=headers,
            background=response.background,
        )
    if not isinstance(response, JSONResponse):
        return response
    data = json.loads(bytes(response.body))
    adapted = chat_to_anthropic(data)
    headers = dict(response.headers)
    headers.pop("content-length", None)
    headers.pop("content-type", None)
    return JSONResponse(
        adapted,
        status_code=response.status_code,
        headers=headers,
    )


@app.post("/v1/router/confirm")
async def confirm(req: ConfirmRequest, authorization: str | None = Header(default=None)):
    principal = _principal(authorization)
    try:
        item = pending_store.claim(req.request_id, principal.owner_id)
    except PendingNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except PendingForbidden as exc:
        raise HTTPException(403, str(exc)) from exc
    except PendingBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    except PendingTerminal as exc:
        raise HTTPException(409, str(exc)) from exc
    except PendingStoreError as exc:
        raise HTTPException(500, str(exc)) from exc
    except Exception as exc:
        logger.error("Confirmation store unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "Confirmation store is temporarily unavailable") from exc
    return await _execute_claimed(
        item,
        req.action,
        principal,
        selected_model=req.selected_model,
        selected_effort=req.selected_reasoning_effort,
        preserve_stream=False,
    )
