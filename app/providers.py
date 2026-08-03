from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx
from fastapi import HTTPException

from .config import settings
from .reliability import CircuitOpen, backoff_delay, circuits, parse_retry_after
from .schemas import CandidateScore, RouteDecision


logger = logging.getLogger("amg.providers")


@dataclass
class StreamOutcome:
    normal_completion: bool = False
    failed: bool = False
    cancelled: bool = False
    error: str | None = None


class UpstreamProtocolError(RuntimeError):
    """The provider responded, but not with a valid configured protocol payload."""


DispatchCallback = Callable[[], Awaitable[None] | None]


async def _notify_dispatch(callback: DispatchCallback | None, state: dict[str, bool]) -> None:
    """Run a confirmation dispatch hook exactly once, immediately before send()."""
    if callback is None or state.get("notified", False):
        return
    result = callback()
    if hasattr(result, "__await__"):
        await result  # type: ignore[misc]
    state["notified"] = True
_CLIENTS: dict[str, httpx.AsyncClient] = {}
_CLIENT_LOCK = asyncio.Lock()
_GLOBAL_SEMAPHORE = asyncio.Semaphore(int(settings.runtime.get("max_upstream_concurrency", 16)))
_PROVIDER_SEMAPHORES: dict[str, asyncio.Semaphore] = {}
_PROVIDER_SEMAPHORE_LOCK = asyncio.Lock()
_PROVIDER_KEY_INDEX: dict[str, int] = {}

_MUTATING_TOOL_TYPES = {
    "shell",
    "computer_use",
    "apply_patch",
    "code_interpreter",
    "mcp",
    "custom",
}
_MUTATING_NAME_RE = re.compile(
    r"(?:delete|remove|write|update|create|deploy|execute|run|send|post|upload|purchase|pay|"
    r"shutdown|reboot|install|uninstall|format|drop|truncate|grant|revoke|archive|move|rename)",
    re.I,
)


def reload_runtime() -> None:
    """Apply new limits to future requests without touching active streams."""
    global _GLOBAL_SEMAPHORE, _PROVIDER_SEMAPHORES, _PROVIDER_KEY_INDEX
    _GLOBAL_SEMAPHORE = asyncio.Semaphore(int(settings.runtime.get("max_upstream_concurrency", 16)))
    _PROVIDER_SEMAPHORES = {}
    _PROVIDER_KEY_INDEX = {}
    circuits.reset_local_state()


def _safe_error_text(value: str, limit: int = 2000) -> str:
    secret_names = {
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "OLLAMA_API_KEY",
        "AMG_API_KEY",
        "AMG_API_KEYS",
        "AMG_ADMIN_API_KEY",
        "AMG_STORE_SECRET",
    }
    for provider_cfg in settings.providers.values():
        env_name = str(provider_cfg.get("api_key_env", ""))
        if env_name:
            secret_names.add(env_name)
        secret_names.update(str(name) for name in provider_cfg.get("env_headers", {}).values())
    for env_name in secret_names:
        secret = os.getenv(env_name, "")
        if secret:
            value = value.replace(secret, "[REDACTED]")
    value = value.replace("\x00", "")
    return value[:limit]


def _provider_keys(cfg: dict[str, Any]) -> list[str]:
    env_names: list[str] = []
    single_env = str(cfg.get("api_key_env", "")).strip()
    if single_env:
        env_names.append(single_env)
    env_names.extend(str(name).strip() for name in cfg.get("api_key_envs", []) if str(name).strip())
    keys = [os.getenv(name, "").strip() for name in env_names]
    plaintext = str(cfg.get("api_key", "")).strip()
    if plaintext:
        keys.append(plaintext)
    return list(dict.fromkeys(key for key in keys if key))


def provider_available(provider: str) -> bool:
    cfg = settings.providers[provider]
    if not cfg.get("auth_required", False):
        return True
    return bool(_provider_keys(cfg))


def provider_auth(provider: str) -> tuple[str, dict[str, str], dict[str, str], set[int]]:
    cfg = settings.providers[provider]
    keys = _provider_keys(cfg)
    if cfg.get("auth_required", False) and not keys:
        raise HTTPException(503, f"Provider {provider!r} has no configured credential")
    index = _PROVIDER_KEY_INDEX.get(provider, 0)
    key = keys[index % len(keys)] if keys else ""
    if keys:
        _PROVIDER_KEY_INDEX[provider] = index + 1
    headers = {str(k): str(v) for k, v in cfg.get("headers", {}).items()}
    for header, env_name in cfg.get("env_headers", {}).items():
        value = os.getenv(str(env_name), "")
        if value:
            headers[str(header)] = value
    if key:
        header_name = str(cfg.get("api_key_header", "Authorization"))
        prefix = str(cfg.get("api_key_prefix", "Bearer "))
        headers[header_name] = f"{prefix}{key}"
    query_params = {str(k): str(v) for k, v in cfg.get("query_params", {}).items()}
    retry_statuses = {int(x) for x in cfg.get("retry_statuses", [408, 429, 500, 502, 503, 504])}
    return str(cfg["base_url"]).rstrip("/"), headers, query_params, retry_statuses


def _endpoint_url(base: str, path: str) -> str:
    if base.endswith("/v1") and path.startswith("/v1/"):
        return base + path[3:]
    return base + path


async def _get_provider_semaphore(provider: str) -> asyncio.Semaphore:
    existing = _PROVIDER_SEMAPHORES.get(provider)
    if existing is not None:
        return existing
    async with _PROVIDER_SEMAPHORE_LOCK:
        existing = _PROVIDER_SEMAPHORES.get(provider)
        if existing is None:
            cfg = settings.providers[provider]
            existing = asyncio.Semaphore(int(cfg.get("max_concurrency", settings.runtime.get("max_upstream_concurrency", 16))))
            _PROVIDER_SEMAPHORES[provider] = existing
        return existing


@asynccontextmanager
async def _capacity(provider: str):
    cfg = settings.providers[provider]
    timeout = float(cfg.get("queue_timeout_seconds", settings.runtime.get("upstream_queue_timeout_seconds", 30)))
    provider_sem = await _get_provider_semaphore(provider)
    global_acquired = False
    provider_acquired = False
    try:
        await asyncio.wait_for(_GLOBAL_SEMAPHORE.acquire(), timeout=timeout)
        global_acquired = True
        await asyncio.wait_for(provider_sem.acquire(), timeout=timeout)
        provider_acquired = True
        yield
    except TimeoutError as exc:
        raise HTTPException(503, "Upstream request queue is full", headers={"Retry-After": "1"}) from exc
    finally:
        if provider_acquired:
            provider_sem.release()
        if global_acquired:
            _GLOBAL_SEMAPHORE.release()


async def _get_client(provider: str) -> httpx.AsyncClient:
    if provider in _CLIENTS:
        return _CLIENTS[provider]
    async with _CLIENT_LOCK:
        if provider in _CLIENTS:
            return _CLIENTS[provider]
        cfg = settings.providers[provider]
        timeout = httpx.Timeout(
            connect=float(cfg.get("connect_timeout_seconds", 10)),
            read=float(cfg.get("read_timeout_seconds", 600)),
            write=float(cfg.get("write_timeout_seconds", 60)),
            pool=float(cfg.get("pool_timeout_seconds", 10)),
        )
        limits = httpx.Limits(
            max_connections=int(cfg.get("max_connections", 50)),
            max_keepalive_connections=int(cfg.get("max_keepalive_connections", 20)),
            keepalive_expiry=float(cfg.get("keepalive_expiry_seconds", 30)),
        )
        _CLIENTS[provider] = httpx.AsyncClient(timeout=timeout, limits=limits, follow_redirects=False)
        return _CLIENTS[provider]


async def close_clients() -> None:
    async with _CLIENT_LOCK:
        clients = list(_CLIENTS.values())
        _CLIENTS.clear()
    for client in clients:
        await client.aclose()


def _candidate_from_decision(decision: RouteDecision) -> CandidateScore:
    for item in decision.candidate_scores:
        if item.model_alias == decision.model_alias and item.reasoning_effort == decision.reasoning_effort:
            return item
    raise RuntimeError("Selected route is missing from candidate diagnostics")


def _prepare_payload(
    path: str,
    payload: dict[str, Any],
    candidate: CandidateScore,
    *,
    safety_identifier: str | None = None,
) -> dict[str, Any]:
    result = copy.deepcopy(payload)
    cfg = settings.models[candidate.model_alias]
    result["model"] = candidate.upstream_model
    result.pop("amg", None)

    endpoint_name = "responses" if path.endswith("/responses") else "chat_completions"
    parameter_map = cfg.get("parameter_map", {}).get(endpoint_name, {})
    for source, target in parameter_map.items():
        if source in result and target not in result:
            result[target] = result.pop(source)
    for parameter in cfg.get("drop_parameters", {}).get(endpoint_name, []):
        result.pop(parameter, None)

    if not cfg.get("supports_tools", False):
        for parameter in ("tools", "tool_choice", "parallel_tool_calls"):
            result.pop(parameter, None)

    media_output = str(cfg.get("primary_output_modality", "text")) != "text"
    if media_output:
        # Media bots need the creative brief and attached references, not the
        # host agent's large system/tool preamble. Keep only the latest user turn.
        if isinstance(result.get("messages"), list):
            user_messages = [item for item in result["messages"] if isinstance(item, dict) and item.get("role") == "user"]
            if user_messages:
                result["messages"] = [user_messages[-1]]
        result.pop("instructions", None)
        for parameter in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
            result.pop(parameter, None)

    if cfg.get("supports_reasoning", False) and candidate.reasoning_effort != "none":
        reasoning_parameter = str(cfg.get("reasoning_parameter", "reasoning_effort"))
        if reasoning_parameter != "reasoning_effort":
            result[reasoning_parameter] = candidate.reasoning_effort
            result.pop("reasoning_effort", None)
            result.pop("reasoning", None)
        elif path.endswith("/responses"):
            reasoning = dict(result.get("reasoning") or {})
            reasoning["effort"] = candidate.reasoning_effort
            result["reasoning"] = reasoning
            result.pop("reasoning_effort", None)
        else:
            result["reasoning_effort"] = candidate.reasoning_effort
            result.pop("reasoning", None)
    else:
        result.pop("reasoning_effort", None)
        result.pop("reasoning", None)
        result.pop(str(cfg.get("reasoning_parameter", "reasoning_effort")), None)

    if (
        safety_identifier
        and bool(settings.providers[candidate.provider].get("supports_safety_identifier", False))
        and bool(settings.runtime.get("inject_safety_identifier", True))
        and "safety_identifier" not in result
    ):
        result["safety_identifier"] = hashlib.sha256(safety_identifier.encode("utf-8")).hexdigest()
    return result


def _latest_user_content(payload: dict[str, Any]) -> tuple[str, Any]:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        value = payload.get("input", "")
        return (str(value) if not isinstance(value, list) else "", value)
    users = [item for item in messages if isinstance(item, dict) and item.get("role") == "user"]
    content = users[-1].get("content", "") if users else ""
    if isinstance(content, str):
        return content, content
    text_parts: list[str] = []
    response_parts: list[dict[str, Any]] = []
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type", ""))
            if item_type in {"text", "input_text"}:
                text = str(item.get("text", ""))
                text_parts.append(text)
                response_parts.append({"type": "input_text", "text": text})
            elif item_type in {"image_url", "input_image"}:
                image = item.get("image_url")
                if isinstance(image, dict):
                    image = image.get("url")
                if image:
                    response_parts.append({"type": "input_image", "image_url": str(image)})
    return "\n".join(part for part in text_parts if part), response_parts or content


def _media_upstream_path(original_path: str, candidate: CandidateScore) -> str:
    route = str(settings.models[candidate.model_alias].get("media_endpoint") or "")
    if route == "responses":
        return "/v1/responses"
    if route == "videos":
        return "/v1/videos"
    return original_path


def _prepare_media_request(
    original_path: str,
    payload: dict[str, Any],
    candidate: CandidateScore,
    *,
    safety_identifier: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Translate a chat media request to the model's actual Poe endpoint."""
    upstream_path = _media_upstream_path(original_path, candidate)
    if upstream_path == original_path:
        prepared = _prepare_payload(
            original_path, payload, candidate, safety_identifier=safety_identifier
        )
        if str(settings.models[candidate.model_alias].get("primary_output_modality", "text")) != "text":
            prepared["stream"] = False
        return upstream_path, prepared
    text, response_input = _latest_user_content(payload)
    if upstream_path == "/v1/responses":
        prepared = _prepare_payload(
            upstream_path, payload, candidate, safety_identifier=safety_identifier
        )
        prepared.pop("messages", None)
        prepared["input"] = response_input or text
        prepared["stream"] = False
        model_cfg = settings.models[candidate.model_alias]
        if "text" in model_cfg.get("output_modalities", []) and "image" in model_cfg.get("output_modalities", []):
            # General Responses models need the native image-generation tool;
            # discard the calling agent's unrelated tool schema for this media turn.
            prepared["tools"] = [{"type": "image_generation"}]
        for key in ("tool_choice", "parallel_tool_calls"):
            prepared.pop(key, None)
        return upstream_path, prepared
    if upstream_path == "/v1/videos":
        prepared: dict[str, Any] = {"model": candidate.upstream_model, "prompt": text}
        media_options = payload.get("media")
        if isinstance(media_options, dict):
            for key in ("seconds", "size", "resolution"):
                if key in media_options:
                    prepared[key] = media_options[key]
        return upstream_path, prepared
    raise UpstreamProtocolError(f"unsupported_media_endpoint:{upstream_path}")


def _generated_media_dir() -> Path:
    configured = str(settings.runtime.get("generated_media_dir", "")).strip()
    root = settings.path.parent.parent
    directory = Path(configured) if configured else root / "data" / "generated_media"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _public_media_url(filename: str) -> str:
    base_url = str(
        settings.runtime.get("media_public_base_url", "http://127.0.0.1:8000/v1/media")
    ).rstrip("/")
    return f"{base_url}/{filename}"


def _persist_base64_media(value: str, extension: str) -> str:
    raw = value.split(",", 1)[-1] if value.startswith("data:") else value
    try:
        blob = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise UpstreamProtocolError("invalid_base64_media") from exc
    if not blob:
        raise UpstreamProtocolError("empty_media_output")
    safe_extension = re.sub(r"[^a-z0-9]", "", extension.lower()) or "png"
    filename = f"{uuid.uuid4().hex}.{safe_extension}"
    (_generated_media_dir() / filename).write_bytes(blob)
    return _public_media_url(filename)


def _image_markdown(data: dict[str, Any]) -> str:
    output = data.get("output") if isinstance(data.get("output"), list) else []
    for item in output:
        if not isinstance(item, dict):
            continue
        result = item.get("result") or item.get("b64_json")
        if isinstance(result, str) and result:
            extension = str(item.get("output_format") or item.get("format") or "png")
            return f"![生成的图片]({_persist_base64_media(result, extension)})"
        url = item.get("url") or item.get("image_url")
        if isinstance(url, str) and url:
            return f"![生成的图片]({url})"
    image_data = data.get("data") if isinstance(data.get("data"), list) else []
    for item in image_data:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("b64_json"), str):
            return f"![生成的图片]({_persist_base64_media(item['b64_json'], 'png')})"
        if isinstance(item.get("url"), str):
            return f"![生成的图片]({item['url']})"
    raise UpstreamProtocolError("image_output_missing")


def _chat_media_envelope(content: str, candidate: CandidateScore, source_id: Any = None) -> dict[str, Any]:
    return {
        "id": str(source_id or ("chatcmpl_" + uuid.uuid4().hex)),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": candidate.upstream_model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
    }


def _adapt_media_response(
    original_path: str,
    upstream_path: str,
    data: dict[str, Any],
    candidate: CandidateScore,
) -> dict[str, Any]:
    modality = str(settings.models[candidate.model_alias].get("primary_output_modality", "text"))
    if modality == "image" and upstream_path == "/v1/responses":
        markdown = _image_markdown(data)
        if original_path.endswith("/responses"):
            return data
        return _chat_media_envelope(markdown, candidate, data.get("id"))
    if modality == "video" and upstream_path == "/v1/videos":
        markdown = str(data.get("_amg_media_markdown") or "")
        if not markdown:
            job_id = str(data.get("id") or "unknown")
            status = str(data.get("status") or "submitted")
            markdown = f"视频生成任务已提交：`{job_id}`（状态：{status}）"
        return _chat_media_envelope(markdown, candidate, data.get("id"))
    return data


def _find_media_url(value: Any) -> str | None:
    if isinstance(value, dict):
        for key in ("video_url", "download_url", "url"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                return candidate
        for nested in value.values():
            found = _find_media_url(nested)
            if found:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = _find_media_url(nested)
            if found:
                return found
    return None


async def _download_video_content(
    client: httpx.AsyncClient,
    base: str,
    headers: dict[str, str],
    query_params: dict[str, str],
    video_id: str,
) -> str | None:
    filename = f"{uuid.uuid4().hex}.mp4"
    target = _generated_media_dir() / filename
    temporary = target.with_suffix(".part")
    limit = int(settings.runtime.get("max_generated_video_bytes", 512 * 1024 * 1024))
    try:
        async with client.stream(
            "GET",
            _endpoint_url(base, f"/v1/videos/{video_id}/content"),
            headers=headers,
            params=query_params,
        ) as response:
            if response.status_code >= 400:
                return None
            total = 0
            with temporary.open("wb") as handle:
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > limit:
                        raise UpstreamProtocolError("generated_video_too_large")
                    handle.write(chunk)
        temporary.replace(target)
        return _public_media_url(filename)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


async def _complete_video_job(
    data: dict[str, Any],
    client: httpx.AsyncClient,
    base: str,
    headers: dict[str, str],
    query_params: dict[str, str],
) -> dict[str, Any]:
    video_id = str(data.get("id") or "")
    if not video_id:
        raise UpstreamProtocolError("video_job_id_missing")
    current = data
    terminal = {"completed", "succeeded", "failed", "cancelled", "canceled"}
    timeout = float(settings.runtime.get("video_poll_timeout_seconds", 600))
    interval = max(1.0, float(settings.runtime.get("video_poll_interval_seconds", 3)))
    deadline = time.monotonic() + timeout
    while str(current.get("status") or "").lower() not in terminal and time.monotonic() < deadline:
        await asyncio.sleep(interval)
        response = await client.get(
            _endpoint_url(base, f"/v1/videos/{video_id}"), headers=headers, params=query_params
        )
        if response.status_code >= 400:
            raise UpstreamProtocolError(f"video_status_http_{response.status_code}")
        parsed = response.json()
        if not isinstance(parsed, dict):
            raise UpstreamProtocolError("invalid_video_status")
        current = parsed
    status = str(current.get("status") or "unknown").lower()
    if status in {"failed", "cancelled", "canceled"}:
        raise UpstreamProtocolError(f"video_generation_{status}")
    direct_url = _find_media_url(current)
    if direct_url:
        current["_amg_media_markdown"] = f"[播放或下载生成的视频]({direct_url})"
        return current
    if status in {"completed", "succeeded"}:
        local_url = await _download_video_content(client, base, headers, query_params, video_id)
        if local_url:
            current["_amg_media_markdown"] = f"[播放或下载生成的视频]({local_url})"
            return current
    current["_amg_media_markdown"] = f"视频生成任务 `{video_id}` 当前状态：{status}"
    return current


def _attempts(decision: RouteDecision) -> list[CandidateScore]:
    primary = _candidate_from_decision(decision)
    seen = {(primary.model_alias, primary.reasoning_effort)}
    result = [primary]
    for item in decision.fallback_candidates:
        key = (item.model_alias, item.reasoning_effort)
        if key not in seen:
            result.append(item)
            seen.add(key)
    return result


def _tool_name(tool: Any) -> str:
    if not isinstance(tool, dict):
        return ""
    function = tool.get("function")
    if isinstance(function, dict):
        return str(function.get("name", ""))
    return str(tool.get("name", ""))


def has_side_effect_risk(payload: dict[str, Any]) -> bool:
    for tool in payload.get("tools", []) if isinstance(payload.get("tools"), list) else []:
        if not isinstance(tool, dict):
            continue
        tool_type = str(tool.get("type", "function"))
        if tool_type in _MUTATING_TOOL_TYPES:
            return True
        if _MUTATING_NAME_RE.search(_tool_name(tool)):
            return True
    return bool(payload.get("background"))


def _error_code_from_bytes(body: bytes) -> str:
    try:
        data = json.loads(body)
    except (ValueError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    error = data.get("error")
    if not isinstance(error, dict):
        return ""
    return str(error.get("code") or error.get("type") or "")


def _successful_envelope_error(data: dict[str, Any]) -> tuple[bool, str, str]:
    """Detect provider error envelopes returned with an incorrect HTTP 2xx status."""
    error = data.get("error")
    if error:
        if isinstance(error, dict):
            code = str(error.get("code") or error.get("type") or "upstream_error")
            return True, code, json.dumps(error, ensure_ascii=False, default=str)
        return True, "upstream_error", str(error)
    event_type = str(data.get("type", "")).lower()
    status = str(data.get("status", "")).lower()
    if event_type in {"error", "response.failed"} or status == "failed":
        return True, event_type or "response_failed", json.dumps(data, ensure_ascii=False, default=str)
    nested = data.get("response")
    if isinstance(nested, dict):
        nested_status = str(nested.get("status", "")).lower()
        nested_error = nested.get("error")
        if nested_status == "failed" or nested_error:
            code = "response_failed"
            if isinstance(nested_error, dict):
                code = str(nested_error.get("code") or nested_error.get("type") or code)
            return True, code, json.dumps(nested_error or nested, ensure_ascii=False, default=str)
    return False, "", ""


def _fallbackable(status_code: int, body: bytes, retry_statuses: set[int], provider: str) -> bool:
    if status_code in retry_statuses:
        return True
    allowed_codes = {
        str(x)
        for x in settings.providers[provider].get(
            "fallback_error_codes",
            ["model_not_found", "unsupported_model", "model_not_available", "deployment_not_found"],
        )
    }
    return _error_code_from_bytes(body) in allowed_codes


def _explicit_safe_for_side_effect_fallback(status_code: int, body: bytes, provider: str) -> bool:
    if status_code == 429:
        return True
    code = _error_code_from_bytes(body)
    allowed = {
        str(x)
        for x in settings.providers[provider].get(
            "fallback_error_codes",
            ["model_not_found", "unsupported_model", "model_not_available", "deployment_not_found"],
        )
    }
    return code in allowed


async def _bounded_body(response: httpx.Response, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > limit:
            raise UpstreamProtocolError(f"upstream_response_exceeded_{limit}_bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _circuit_key(candidate: CandidateScore, path: str) -> str:
    endpoint = "responses" if path.endswith("/responses") else "chat_completions"
    return f"{candidate.provider}:{candidate.upstream_model}:{endpoint}"


def _circuit_cfg(provider: str) -> tuple[int, float]:
    cfg = settings.providers[provider]
    return int(cfg.get("circuit_failure_threshold", 5)), float(cfg.get("circuit_recovery_seconds", 60))


def _upstream_http_exception(status_code: int, body: bytes, headers: httpx.Headers | None = None) -> HTTPException:
    safe = _safe_error_text(body.decode("utf-8", errors="replace"))
    output_headers: dict[str, str] = {}
    if headers is not None and headers.get("retry-after"):
        output_headers["Retry-After"] = headers["retry-after"]
    return HTTPException(status_code, detail=safe or f"Upstream HTTP {status_code}", headers=output_headers or None)


def _all_failed_exception(errors: list[str], statuses: list[int], retry_afters: list[float]) -> HTTPException:
    headers: dict[str, str] = {}
    if retry_afters:
        headers["Retry-After"] = str(max(1, int(min(retry_afters))))
    if statuses and all(status == 429 for status in statuses):
        return HTTPException(429, "All eligible upstream routes are rate limited", headers=headers or None)
    if not statuses or all(status in {429, 503} for status in statuses):
        return HTTPException(503, "No eligible upstream route is currently available: " + "; ".join(errors), headers=headers or None)
    return HTTPException(502, "All safe route candidates failed: " + "; ".join(errors), headers=headers or None)


async def proxy_json(
    path: str,
    payload: dict[str, Any],
    decision: RouteDecision,
    *,
    safety_identifier: str | None = None,
    on_dispatch: DispatchCallback | None = None,
) -> tuple[dict[str, Any], CandidateScore]:
    errors: list[str] = []
    statuses: list[int] = []
    retry_afters: list[float] = []
    side_effect_risk = has_side_effect_risk(payload) or decision.assessment.output_modality != "text"
    response_limit = int(settings.runtime.get("max_upstream_response_bytes", 64 * 1024 * 1024))
    error_limit = int(settings.runtime.get("max_upstream_error_bytes", 1024 * 1024))
    dispatch_state = {"notified": False}

    for candidate in _attempts(decision):
        cfg = settings.providers[candidate.provider]
        attempt_path = _media_upstream_path(path, candidate)
        threshold, recovery = _circuit_cfg(candidate.provider)
        circuit_key = _circuit_key(candidate, attempt_path)
        try:
            half_open_probe = await circuits.acquire(circuit_key)
        except CircuitOpen as exc:
            errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: circuit open")
            statuses.append(503)
            retry_afters.append(exc.retry_after)
            continue

        try:
            base, headers, query_params, retry_statuses = provider_auth(candidate.provider)
        except HTTPException as exc:
            await circuits.release_probe(circuit_key)
            errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: {exc.detail}")
            statuses.append(exc.status_code)
            continue

        attempt_path, prepared = _prepare_media_request(
            path, payload, candidate, safety_identifier=safety_identifier
        )
        client = await _get_client(candidate.provider)
        max_retries = 0 if side_effect_risk or half_open_probe else int(cfg.get("max_retries_per_candidate", 1))

        for retry_index in range(max_retries + 1):
            response: httpx.Response | None = None
            sent = False
            try:
                async with _capacity(candidate.provider):
                    request = client.build_request(
                        "POST", _endpoint_url(base, attempt_path), headers=headers, params=query_params, json=prepared
                    )
                    await _notify_dispatch(on_dispatch, dispatch_state)
                    sent = True
                    response = await client.send(request, stream=True)
                    limit = response_limit if response.status_code < 400 else error_limit
                    body = await _bounded_body(response, limit)
                await response.aclose()

                if response.status_code < 400:
                    try:
                        data = json.loads(body)
                    except (json.JSONDecodeError, ValueError) as exc:
                        raise UpstreamProtocolError("invalid_json") from exc
                    if not isinstance(data, dict):
                        raise UpstreamProtocolError("invalid_json_shape")
                    is_error, error_code, error_text = _successful_envelope_error(data)
                    if is_error:
                        await circuits.failure(
                            circuit_key, threshold=threshold, recovery_seconds=recovery, error=error_code
                        )
                        errors.append(
                            f"{candidate.model_alias}@{candidate.reasoning_effort}: 2xx error envelope {error_code}"
                        )
                        statuses.append(502)
                        encoded = json.dumps(
                            {"error": {"code": error_code, "message": error_text}},
                            ensure_ascii=False,
                        ).encode("utf-8")
                        if side_effect_risk and not _explicit_safe_for_side_effect_fallback(200, encoded, candidate.provider):
                            raise HTTPException(
                                502,
                                detail={
                                    "message": "The provider returned an error envelope after a potentially mutating request was dispatched. Execution state is uncertain, so fallback was suppressed.",
                                    "type": "upstream_state_uncertain",
                                    "code": "upstream_execution_uncertain",
                                },
                            )
                        if retry_index < max_retries:
                            await asyncio.sleep(backoff_delay(retry_index))
                            continue
                        break
                    if attempt_path == "/v1/videos":
                        data = await _complete_video_job(data, client, base, headers, query_params)
                    data = _adapt_media_response(path, attempt_path, data, candidate)
                    await circuits.success(circuit_key)
                    return data, candidate

                statuses.append(response.status_code)
                errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: HTTP {response.status_code}")
                retry_after = parse_retry_after(
                    response.headers.get("retry-after"),
                    cap_seconds=float(cfg.get("max_retry_after_seconds", 30)),
                )
                if retry_after is not None:
                    retry_afters.append(retry_after)
                fallbackable = _fallbackable(response.status_code, body, retry_statuses, candidate.provider)
                if response.status_code == 429 or response.status_code >= 500:
                    await circuits.failure(
                        circuit_key, threshold=threshold, recovery_seconds=recovery, error=f"http_{response.status_code}"
                    )
                else:
                    await circuits.release_probe(circuit_key)

                if not fallbackable:
                    raise _upstream_http_exception(response.status_code, body, response.headers)
                if side_effect_risk and not _explicit_safe_for_side_effect_fallback(
                    response.status_code, body, candidate.provider
                ):
                    raise HTTPException(
                        502,
                        detail={
                            "message": "Upstream rejected a request containing potentially mutating tools; automatic retry/fallback was suppressed because execution state may be uncertain.",
                            "type": "upstream_state_uncertain",
                            "code": "side_effect_fallback_suppressed",
                        },
                    )
                if retry_index < max_retries:
                    await asyncio.sleep(
                        backoff_delay(
                            retry_index,
                            retry_after=retry_after,
                            cap_seconds=float(cfg.get("max_retry_after_seconds", 30)),
                        )
                    )
                    continue
                break

            except UpstreamProtocolError as exc:
                if response is not None:
                    await response.aclose()
                await circuits.failure(
                    circuit_key, threshold=threshold, recovery_seconds=recovery, error=str(exc)
                )
                errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: {exc}")
                statuses.append(502)
                if side_effect_risk and sent:
                    raise HTTPException(
                        502,
                        detail={
                            "message": "The provider returned an invalid or oversized response after a potentially mutating request was dispatched. Execution state is uncertain, so fallback was suppressed.",
                            "type": "upstream_state_uncertain",
                            "code": "upstream_execution_uncertain",
                        },
                    ) from exc
                if retry_index < max_retries:
                    await asyncio.sleep(backoff_delay(retry_index))
                    continue
                break
            except HTTPException as exc:
                if response is not None:
                    await response.aclose()
                if not sent and exc.status_code == 503:
                    await circuits.release_probe(circuit_key)
                    errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: {exc.detail}")
                    statuses.append(503)
                    retry = None
                    if exc.headers:
                        retry = parse_retry_after(
                            exc.headers.get("Retry-After"), cap_seconds=float(cfg.get("max_retry_after_seconds", 30))
                        )
                    if retry is not None:
                        retry_afters.append(retry)
                    break
                raise
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                if response is not None:
                    await response.aclose()
                await circuits.failure(
                    circuit_key, threshold=threshold, recovery_seconds=recovery, error=type(exc).__name__
                )
                errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: {type(exc).__name__}")
                statuses.append(503)
                if side_effect_risk and sent:
                    raise HTTPException(
                        502,
                        detail={
                            "message": "The upstream connection failed after dispatch of a request containing potentially mutating tools. The execution state is unknown, so the gateway did not retry or switch models.",
                            "type": "upstream_state_uncertain",
                            "code": "upstream_execution_uncertain",
                        },
                    ) from exc
                if retry_index < max_retries:
                    await asyncio.sleep(backoff_delay(retry_index))
                    continue
                break
            except httpx.HTTPError as exc:
                if response is not None:
                    await response.aclose()
                await circuits.failure(
                    circuit_key, threshold=threshold, recovery_seconds=recovery, error=type(exc).__name__
                )
                errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: {type(exc).__name__}")
                statuses.append(502)
                if side_effect_risk and sent:
                    raise HTTPException(
                        502,
                        detail={
                            "message": "The upstream request failed after dispatch and may have produced side effects. Automatic retry/fallback was suppressed.",
                            "type": "upstream_state_uncertain",
                            "code": "upstream_execution_uncertain",
                        },
                    ) from exc
                break
            except Exception:
                if response is not None:
                    await response.aclose()
                if not sent:
                    await circuits.release_probe(circuit_key)
                raise

    raise _all_failed_exception(errors, statuses, retry_afters)


def _stream_error_event(path: str, message: str) -> bytes:
    safe = _safe_error_text(message, 800)
    if path.endswith("/responses"):
        payload = {"type": "error", "error": {"type": "upstream_stream_error", "message": safe}}
        return f"event: error\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
    payload = {"error": {"type": "upstream_stream_error", "message": safe}}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _first_sse_event_is_error(blob: bytes) -> tuple[bool, str]:
    text = blob.decode("utf-8", errors="replace")
    event_name = ""
    data_lines: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.startswith("event:"):
            event_name = line[6:].strip().lower()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
    data_text = "\n".join(data_lines).strip()
    if event_name == "error":
        return True, data_text or "upstream SSE error"
    if not data_text or data_text == "[DONE]":
        return False, ""
    try:
        data = json.loads(data_text)
    except (json.JSONDecodeError, ValueError):
        return False, ""
    if not isinstance(data, dict):
        return False, ""
    if "error" in data:
        return True, json.dumps(data.get("error"), ensure_ascii=False, default=str)
    event_type = str(data.get("type", "")).lower()
    if event_type in {"error", "response.failed"}:
        return True, json.dumps(data, ensure_ascii=False, default=str)
    response = data.get("response")
    if isinstance(response, dict) and str(response.get("status", "")).lower() == "failed":
        return True, json.dumps(response.get("error") or response, ensure_ascii=False, default=str)
    return False, ""


def _sse_event_boundary(buffer: bytes | bytearray) -> tuple[int, int] | None:
    positions = []
    lf = buffer.find(b"\n\n")
    if lf >= 0:
        positions.append((lf, 2))
    crlf = buffer.find(b"\r\n\r\n")
    if crlf >= 0:
        positions.append((crlf, 4))
    return min(positions, default=None, key=lambda item: item[0])


def _sse_terminal_event(blob: bytes, path: str) -> bool:
    text = blob.decode("utf-8", errors="replace").replace("\r\n", "\n")
    if not path.endswith("/responses"):
        return any(line.strip() == "data: [DONE]" for line in text.splitlines())
    if any(line.strip().lower() == "event: response.completed" for line in text.splitlines()):
        return True
    data_lines = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
    for data_text in data_lines:
        try:
            value = json.loads(data_text)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(value, dict):
            if str(value.get("type", "")).lower() == "response.completed":
                return True
            response = value.get("response")
            if isinstance(response, dict) and str(response.get("status", "")).lower() == "completed":
                return True
    return False


def _prepend_stream(prefix: bytes, iterator: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    async def chained() -> AsyncIterator[bytes]:
        try:
            if prefix:
                yield prefix
            async for chunk in iterator:
                yield chunk
        finally:
            aclose = getattr(iterator, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception as exc:
                    logger.debug("Ignoring upstream iterator close error: %s", type(exc).__name__)

    return chained()


async def _prefetch_first_event(
    raw_iterator: AsyncIterator[bytes],
    *,
    max_bytes: int,
) -> tuple[bytes, AsyncIterator[bytes]]:
    buffer = bytearray()
    while True:
        chunk = await raw_iterator.__anext__()
        if not chunk:
            continue
        buffer.extend(chunk)
        boundary = _sse_event_boundary(buffer)
        if boundary is not None:
            index, delimiter_length = boundary
            event_end = index + delimiter_length
            if event_end > max_bytes:
                raise UpstreamProtocolError("first_sse_event_too_large")
            first = bytes(buffer[:event_end])
            tail = bytes(buffer[event_end:])
            return first, _prepend_stream(tail, raw_iterator)
        if len(buffer) > max_bytes:
            raise UpstreamProtocolError("first_sse_event_too_large")


class ManagedUpstreamStream:
    """Own the upstream response, capacity lease, health outcome, and cleanup."""

    def __init__(
        self,
        *,
        response: httpx.Response,
        first: bytes,
        rest: AsyncIterator[bytes],
        capacity_ctx: Any,
        circuit_key: str,
        threshold: int,
        recovery: float,
        path: str,
        candidate: CandidateScore,
        max_bytes: int,
        max_seconds: float,
        outcome: StreamOutcome,
    ) -> None:
        self.response = response
        self.first = first
        self.rest = rest
        self.capacity_ctx = capacity_ctx
        self.circuit_key = circuit_key
        self.threshold = threshold
        self.recovery = recovery
        self.path = path
        self.candidate = candidate
        self.max_bytes = max_bytes
        self.max_seconds = max_seconds
        self.outcome = outcome
        self.total = 0
        self.started = time.monotonic()
        self.first_pending = True
        self.error_chunks: list[bytes] = []
        self.closed = False
        self.require_terminal_event = bool(settings.runtime.get("require_stream_terminal_event", True))
        self.max_event_bytes = int(settings.runtime.get("first_sse_event_max_bytes", 256 * 1024))
        self.terminal_seen = False
        self._monitor_buffer = bytearray()
        self._stop_after_current = False
        self._close_lock = asyncio.Lock()

    def __aiter__(self) -> "ManagedUpstreamStream":
        return self

    async def _close(self) -> None:
        async with self._close_lock:
            if self.closed:
                return
            self.closed = True
            try:
                aclose = getattr(self.rest, "aclose", None)
                if callable(aclose):
                    await aclose()
            except Exception as exc:
                logger.debug("Ignoring upstream iterator close error: %s", type(exc).__name__)
            try:
                await self.response.aclose()
            finally:
                await self.capacity_ctx.__aexit__(None, None, None)

    async def aclose(self) -> None:
        if not self.outcome.normal_completion and not self.outcome.failed:
            self.outcome.cancelled = True
            self.outcome.error = self.outcome.error or "stream_closed_before_completion"
        await self._close()

    async def _mark_failed(self, error: str) -> None:
        if self.outcome.failed:
            return
        self.outcome.failed = True
        self.outcome.error = error
        await circuits.failure(
            self.circuit_key,
            threshold=self.threshold,
            recovery_seconds=self.recovery,
            error=error,
        )
        logger.warning(
            "Upstream stream terminated; fallback suppressed after output began: %s",
            error,
            extra={
                "provider": self.candidate.provider,
                "route": f"{self.candidate.model_alias}@{self.candidate.reasoning_effort}",
            },
        )

    async def _fail(self, error: str) -> bytes:
        await self._mark_failed(error)
        self.error_chunks = [
            _stream_error_event(
                self.path,
                "The selected upstream stream ended unexpectedly; no second model was mixed into this response.",
            )
        ]
        if not self.path.endswith("/responses"):
            self.error_chunks.append(b"data: [DONE]\n\n")
        await self._close()
        return self.error_chunks.pop(0)

    async def _observe_sse(self, chunk: bytes) -> str | None:
        self._monitor_buffer.extend(chunk)
        while True:
            boundary = _sse_event_boundary(self._monitor_buffer)
            if boundary is None:
                if len(self._monitor_buffer) > self.max_event_bytes:
                    return "sse_event_size_limit"
                return None
            index, delimiter_length = boundary
            event_end = index + delimiter_length
            if event_end > self.max_event_bytes:
                return "sse_event_size_limit"
            event = bytes(self._monitor_buffer[:event_end])
            del self._monitor_buffer[:event_end]
            is_error, _ = _first_sse_event_is_error(event)
            if is_error:
                await self._mark_failed("upstream_sse_error_event")
                self._stop_after_current = True
                return None
            if _sse_terminal_event(event, self.path):
                self.terminal_seen = True

    async def __anext__(self) -> bytes:
        if self.error_chunks:
            return self.error_chunks.pop(0)
        if self._stop_after_current:
            await self._close()
            raise StopAsyncIteration
        if self.closed:
            raise StopAsyncIteration
        try:
            while True:
                if self.first_pending:
                    self.first_pending = False
                    chunk = self.first
                else:
                    remaining = self.max_seconds - (time.monotonic() - self.started)
                    if remaining <= 0:
                        return await self._fail("stream_duration_limit")
                    chunk = await asyncio.wait_for(self.rest.__anext__(), timeout=remaining)
                if chunk:
                    break
            self.total += len(chunk)
            if self.total > self.max_bytes:
                return await self._fail("stream_size_limit")
            if time.monotonic() - self.started > self.max_seconds:
                return await self._fail("stream_duration_limit")
            monitor_error = await self._observe_sse(chunk)
            if monitor_error:
                return await self._fail(monitor_error)
            return chunk
        except StopAsyncIteration:
            if self.require_terminal_event and not self.terminal_seen:
                return await self._fail("stream_ended_without_terminal_event")
            self.outcome.normal_completion = True
            await circuits.success(self.circuit_key)
            await self._close()
            raise
        except asyncio.CancelledError:
            self.outcome.cancelled = True
            self.outcome.error = "client_cancelled"
            await self._close()
            raise
        except (TimeoutError, httpx.HTTPError, RuntimeError, UpstreamProtocolError) as exc:
            return await self._fail(type(exc).__name__ if not str(exc) else str(exc))


async def prepare_stream(
    path: str,
    payload: dict[str, Any],
    decision: RouteDecision,
    *,
    safety_identifier: str | None = None,
    on_dispatch: DispatchCallback | None = None,
) -> tuple[ManagedUpstreamStream, CandidateScore, StreamOutcome]:
    """Open one upstream stream without ever mixing output from two models."""
    errors: list[str] = []
    statuses: list[int] = []
    retry_afters: list[float] = []
    side_effect_risk = has_side_effect_risk(payload)
    error_limit = int(settings.runtime.get("max_upstream_error_bytes", 1024 * 1024))
    first_event_limit = int(settings.runtime.get("first_sse_event_max_bytes", 256 * 1024))
    max_stream_bytes = int(settings.runtime.get("max_stream_bytes", 256 * 1024 * 1024))
    max_stream_seconds = float(settings.runtime.get("max_stream_seconds", 3600))
    dispatch_state = {"notified": False}

    for candidate in _attempts(decision):
        cfg = settings.providers[candidate.provider]
        threshold, recovery = _circuit_cfg(candidate.provider)
        circuit_key = _circuit_key(candidate, path)
        try:
            half_open_probe = await circuits.acquire(circuit_key)
        except CircuitOpen as exc:
            errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: circuit open")
            statuses.append(503)
            retry_afters.append(exc.retry_after)
            continue

        try:
            base, headers, query_params, retry_statuses = provider_auth(candidate.provider)
        except HTTPException as exc:
            await circuits.release_probe(circuit_key)
            errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: {exc.detail}")
            statuses.append(exc.status_code)
            continue

        prepared = _prepare_payload(path, payload, candidate, safety_identifier=safety_identifier)
        prepared["stream"] = True
        client = await _get_client(candidate.provider)
        max_retries = 0 if side_effect_risk or half_open_probe else int(cfg.get("max_retries_per_candidate", 1))

        for retry_index in range(max_retries + 1):
            capacity = _capacity(candidate.provider)
            capacity_entered = False
            response: httpx.Response | None = None
            sent = False
            try:
                await capacity.__aenter__()
                capacity_entered = True
                request = client.build_request(
                    "POST", _endpoint_url(base, path), headers=headers, params=query_params, json=prepared
                )
                await _notify_dispatch(on_dispatch, dispatch_state)
                sent = True
                response = await client.send(request, stream=True)

                if response.status_code >= 400:
                    body = await _bounded_body(response, error_limit)
                    await response.aclose()
                    await capacity.__aexit__(None, None, None)
                    capacity_entered = False
                    statuses.append(response.status_code)
                    errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: HTTP {response.status_code}")
                    retry_after = parse_retry_after(
                        response.headers.get("retry-after"),
                        cap_seconds=float(cfg.get("max_retry_after_seconds", 30)),
                    )
                    if retry_after is not None:
                        retry_afters.append(retry_after)
                    if response.status_code == 429 or response.status_code >= 500:
                        await circuits.failure(
                            circuit_key,
                            threshold=threshold,
                            recovery_seconds=recovery,
                            error=f"http_{response.status_code}",
                        )
                    else:
                        await circuits.release_probe(circuit_key)
                    if not _fallbackable(response.status_code, body, retry_statuses, candidate.provider):
                        raise _upstream_http_exception(response.status_code, body, response.headers)
                    if side_effect_risk and not _explicit_safe_for_side_effect_fallback(
                        response.status_code, body, candidate.provider
                    ):
                        raise HTTPException(
                            502,
                            detail={
                                "message": "Potentially mutating streamed request was rejected; execution state may be uncertain, so fallback was suppressed.",
                                "type": "upstream_state_uncertain",
                                "code": "side_effect_fallback_suppressed",
                            },
                        )
                    if retry_index < max_retries:
                        await asyncio.sleep(
                            backoff_delay(
                                retry_index,
                                retry_after=retry_after,
                                cap_seconds=float(cfg.get("max_retry_after_seconds", 30)),
                            )
                        )
                        continue
                    break

                raw_iterator = response.aiter_raw()
                first_blob, remainder = await _prefetch_first_event(
                    raw_iterator, max_bytes=first_event_limit
                )
                is_error, error_text = _first_sse_event_is_error(first_blob)
                if is_error:
                    await response.aclose()
                    await capacity.__aexit__(None, None, None)
                    capacity_entered = False
                    await circuits.failure(
                        circuit_key, threshold=threshold, recovery_seconds=recovery, error="sse_error_event"
                    )
                    errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: SSE error before output")
                    statuses.append(502)
                    encoded = error_text.encode("utf-8", errors="replace")
                    if side_effect_risk and not _explicit_safe_for_side_effect_fallback(200, encoded, candidate.provider):
                        raise HTTPException(
                            502,
                            detail={
                                "message": "Upstream returned an error event for a potentially mutating streamed request; execution state may be uncertain, so fallback was suppressed.",
                                "type": "upstream_state_uncertain",
                                "code": "side_effect_fallback_suppressed",
                                "upstream": _safe_error_text(error_text, 500),
                            },
                        )
                    if retry_index < max_retries:
                        await asyncio.sleep(backoff_delay(retry_index))
                        continue
                    break

                outcome = StreamOutcome()
                stream = ManagedUpstreamStream(
                    response=response,
                    first=first_blob,
                    rest=remainder,
                    capacity_ctx=capacity,
                    circuit_key=circuit_key,
                    threshold=threshold,
                    recovery=recovery,
                    path=path,
                    candidate=candidate,
                    max_bytes=max_stream_bytes,
                    max_seconds=max_stream_seconds,
                    outcome=outcome,
                )
                return stream, candidate, outcome

            except StopAsyncIteration:
                if response is not None:
                    await response.aclose()
                if capacity_entered:
                    await capacity.__aexit__(None, None, None)
                await circuits.failure(
                    circuit_key, threshold=threshold, recovery_seconds=recovery, error="empty_stream"
                )
                errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: empty stream")
                statuses.append(502)
                if side_effect_risk and sent:
                    raise HTTPException(
                        502,
                        detail={
                            "message": "The provider returned an empty stream after a potentially mutating request was dispatched. Execution state is uncertain.",
                            "type": "upstream_state_uncertain",
                            "code": "upstream_execution_uncertain",
                        },
                    )
                if retry_index < max_retries:
                    await asyncio.sleep(backoff_delay(retry_index))
                    continue
                break
            except UpstreamProtocolError as exc:
                if response is not None:
                    await response.aclose()
                if capacity_entered:
                    await capacity.__aexit__(None, None, None)
                await circuits.failure(
                    circuit_key, threshold=threshold, recovery_seconds=recovery, error=str(exc)
                )
                errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: {exc}")
                statuses.append(502)
                if side_effect_risk and sent:
                    raise HTTPException(
                        502,
                        detail={
                            "message": "The provider returned an invalid stream after a potentially mutating request was dispatched. Execution state is uncertain.",
                            "type": "upstream_state_uncertain",
                            "code": "upstream_execution_uncertain",
                        },
                    ) from exc
                if retry_index < max_retries:
                    await asyncio.sleep(backoff_delay(retry_index))
                    continue
                break
            except HTTPException as exc:
                if response is not None:
                    await response.aclose()
                if capacity_entered:
                    await capacity.__aexit__(None, None, None)
                if not sent and exc.status_code == 503:
                    await circuits.release_probe(circuit_key)
                    errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: {exc.detail}")
                    statuses.append(503)
                    retry = None
                    if exc.headers:
                        retry = parse_retry_after(
                            exc.headers.get("Retry-After"), cap_seconds=float(cfg.get("max_retry_after_seconds", 30))
                        )
                    if retry is not None:
                        retry_afters.append(retry)
                    break
                raise
            except asyncio.CancelledError:
                if response is not None:
                    await response.aclose()
                if capacity_entered:
                    await capacity.__aexit__(None, None, None)
                await circuits.release_probe(circuit_key)
                raise
            except (httpx.HTTPError, RuntimeError) as exc:
                if response is not None:
                    await response.aclose()
                if capacity_entered:
                    await capacity.__aexit__(None, None, None)
                await circuits.failure(
                    circuit_key, threshold=threshold, recovery_seconds=recovery, error=type(exc).__name__
                )
                errors.append(f"{candidate.model_alias}@{candidate.reasoning_effort}: {type(exc).__name__}")
                statuses.append(503)
                if side_effect_risk and sent:
                    raise HTTPException(
                        502,
                        detail={
                            "message": "The upstream stream failed after a potentially mutating request was dispatched. Execution state is unknown; fallback was suppressed.",
                            "type": "upstream_state_uncertain",
                            "code": "upstream_execution_uncertain",
                        },
                    ) from exc
                if retry_index < max_retries:
                    await asyncio.sleep(backoff_delay(retry_index))
                    continue
                break
            except Exception:
                if response is not None:
                    await response.aclose()
                if capacity_entered:
                    await capacity.__aexit__(None, None, None)
                if not sent:
                    await circuits.release_probe(circuit_key)
                raise

    raise _all_failed_exception(errors, statuses, retry_afters)
