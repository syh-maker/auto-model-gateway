from __future__ import annotations

import copy
import json
import time
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main as main_module
from app import providers
from app.config import ConfigError, Settings, settings
from app.main import app
from app.pending_store import PendingStore, PendingTerminal
from app.reliability import CircuitOpen, CircuitRegistry, parse_retry_after
from app.schemas import ChatRequest, ResponseRequest
from app.selector import select_route
from app.task_analysis import analyze_rules, extract_request_context


def _decision(text: str = "分析这个较复杂的 Python 报错并给出修复代码"):
    payload = {"messages": [{"role": "user", "content": text}]}
    assessment = analyze_rules(extract_request_context(payload, "chat"))
    return select_route("auto", assessment, "chat_completions", {})


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def build_request(self, method, url, headers=None, params=None, json=None):
        return httpx.Request(method, url, headers=headers, params=params, json=json)

    async def send(self, request, stream=False):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        response.request = request
        return response


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = list(chunks)

    async def __aiter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk


@pytest.mark.asyncio
async def test_circuit_breaker_allows_only_one_half_open_probe(monkeypatch):
    registry = CircuitRegistry()
    clock = {"now": 100.0}
    monkeypatch.setattr("app.reliability.time.monotonic", lambda: clock["now"])
    await registry.failure("route", threshold=1, recovery_seconds=10, error="boom")
    with pytest.raises(CircuitOpen):
        await registry.acquire("route")
    clock["now"] = 111.0
    await registry.acquire("route")
    with pytest.raises(CircuitOpen):
        await registry.acquire("route")
    await registry.release_probe("route")
    await registry.acquire("route")


def test_retry_after_is_capped_and_invalid_values_are_ignored(monkeypatch):
    assert parse_retry_after("999", cap_seconds=30) == 30
    assert parse_retry_after("-2", cap_seconds=30) == 0
    assert parse_retry_after("not-a-date", cap_seconds=30) is None


def test_duplicate_yaml_keys_are_rejected(tmp_path: Path, monkeypatch):
    path = tmp_path / "duplicate.yaml"
    path.write_text("providers: {}\nproviders: {}\n", encoding="utf-8")
    monkeypatch.setenv("AMG_CONFIG", str(path))
    with pytest.raises(ConfigError, match="Duplicate YAML key"):
        Settings()


def test_non_finite_and_boolean_numeric_config_values_are_rejected(tmp_path: Path, monkeypatch):
    data = copy.deepcopy(settings.data)
    data["profiles"]["balanced"]["quality_weight"] = float("nan")
    path = tmp_path / "nan.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("AMG_CONFIG", str(path))
    with pytest.raises(ConfigError, match="finite"):
        Settings()

    data = copy.deepcopy(settings.data)
    data["profiles"]["balanced"]["quality_weight"] = True
    path2 = tmp_path / "bool.yaml"
    path2.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("AMG_CONFIG", str(path2))
    with pytest.raises(ConfigError, match="numeric"):
        Settings()


def test_request_schemas_reject_header_injection_and_boolean_token_limits():
    with pytest.raises(Exception):
        ChatRequest.model_validate({
            "model": "auto\r\nX-Evil: 1",
            "messages": [{"role": "user", "content": "hello"}],
        })
    with pytest.raises(Exception):
        ChatRequest.model_validate({
            "model": "auto",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": True,
        })
    with pytest.raises(Exception):
        ResponseRequest.model_validate({"model": "auto", "input": "hello", "max_output_tokens": True})


def test_missing_upstream_credentials_returns_503_not_bad_request(monkeypatch):
    monkeypatch.setattr(settings, "allow_unauthenticated", True)
    monkeypatch.setattr(settings, "api_key", "")
    monkeypatch.setitem(settings.providers["cloud_primary"], "auth_required", True)
    monkeypatch.delenv("PRIMARY_API_KEY", raising=False)
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": "你好"}]},
        )
    assert response.status_code == 503
    assert response.headers.get("retry-after") == "5"
    assert "credentials" in response.json()["error"]["message"].lower()


def test_admin_endpoints_are_isolated_from_client_keys(monkeypatch):
    monkeypatch.setattr(settings, "allow_unauthenticated", False)
    monkeypatch.setattr(settings, "api_key", "")
    monkeypatch.setenv(
        "AMG_API_KEYS",
        json.dumps({
            "hermes": {"key": "hermes-secret", "role": "client"},
            "admin": {"key": "admin-secret", "role": "admin"},
        }),
    )
    with TestClient(app) as client:
        denied = client.get(
            "/v1/router/circuits",
            headers={"Authorization": "Bearer hermes-secret"},
        )
        allowed = client.get(
            "/v1/router/circuits",
            headers={"Authorization": "Bearer admin-secret"},
        )
    assert denied.status_code == 403
    assert allowed.status_code == 200


def test_completed_confirmation_cannot_be_replayed(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "store_secret", "terminal-state-secret")
    store = PendingStore(tmp_path / "terminal.sqlite3")
    store.save(
        "amg_0123456789abcdef",
        "owner:key",
        "chat",
        {"messages": []},
        _decision(),
        time.time() + 60,
    )
    store.claim("amg_0123456789abcdef", "owner:key")
    store.mark_dispatched("amg_0123456789abcdef", "owner:key")
    store.complete("amg_0123456789abcdef", "owner:key")
    with pytest.raises(PendingTerminal) as exc:
        store.claim("amg_0123456789abcdef", "owner:key")
    assert exc.value.state == "completed"
    with pytest.raises(PendingTerminal) as exc2:
        store.cancel("amg_0123456789abcdef", "owner:key")
    assert exc2.value.state == "completed"


def test_stale_dispatched_confirmation_becomes_uncertain(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "store_secret", "stale-dispatch-secret")
    store = PendingStore(tmp_path / "stale.sqlite3")
    request_id = "amg_abcdef0123456789"
    store.save(request_id, "owner:key", "chat", {"messages": []}, _decision(), time.time() + 60)
    store.claim(request_id, "owner:key")
    store.mark_dispatched(request_id, "owner:key")
    with store._connection() as conn:
        conn.execute("UPDATE pending_requests SET lease_until=? WHERE request_id=?", (time.time() - 1, request_id))
    store.cleanup()
    assert store.status(request_id, "owner:key")["state"] == "uncertain"
    with pytest.raises(PendingTerminal):
        store.claim(request_id, "owner:key")


@pytest.mark.asyncio
async def test_non_streaming_2xx_error_envelope_falls_back_before_return(monkeypatch):
    fake = FakeClient([
        httpx.Response(200, json={"error": {"code": "model_not_found", "message": "gone"}}),
        httpx.Response(200, json={"id": "ok", "choices": []}),
    ])

    async def get_client(_):
        return fake

    monkeypatch.setattr(providers, "_get_client", get_client)
    monkeypatch.setattr(providers, "provider_auth", lambda _: ("https://example.test", {}, {}, {429, 500, 503}))
    monkeypatch.setitem(settings.providers["cloud_primary"], "max_retries_per_candidate", 1)
    providers.reload_runtime()
    data, actual = await providers.proxy_json(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "hello"}]},
        _decision(),
    )
    assert data["id"] == "ok"
    assert actual.model_alias == "economy"
    assert len(fake.requests) == 2


@pytest.mark.asyncio
async def test_mutating_request_network_failure_is_not_retried_or_fallen_back(monkeypatch):
    fake = FakeClient([httpx.ReadTimeout("timed out")])
    dispatched = 0

    async def get_client(_):
        return fake

    async def on_dispatch():
        nonlocal dispatched
        dispatched += 1

    monkeypatch.setattr(providers, "_get_client", get_client)
    monkeypatch.setattr(providers, "provider_auth", lambda _: ("https://example.test", {}, {}, {429, 500, 503}))
    providers.reload_runtime()
    with pytest.raises(HTTPException) as exc:
        await providers.proxy_json(
            "/v1/chat/completions",
            {
                "messages": [{"role": "user", "content": "run it"}],
                "tools": [{"type": "shell", "name": "execute_command"}],
            },
            _decision(),
            on_dispatch=on_dispatch,
        )
    assert exc.value.status_code == 502
    assert exc.value.detail["type"] == "upstream_state_uncertain"
    assert dispatched == 1
    assert len(fake.requests) == 1


@pytest.mark.asyncio
async def test_streaming_sse_error_before_output_can_retry_safely(monkeypatch):
    fake = FakeClient([
        httpx.Response(200, stream=Chunks([b'event: error\ndata: {"error":{"code":"busy"}}\n\n'])),
        httpx.Response(200, stream=Chunks([b"data: ok\n\n", b"data: [DONE]\n\n"])),
    ])

    async def get_client(_):
        return fake

    monkeypatch.setattr(providers, "_get_client", get_client)
    monkeypatch.setattr(providers, "provider_auth", lambda _: ("https://example.test", {}, {}, {429, 500, 503}))
    providers.reload_runtime()
    stream, _, outcome = await providers.prepare_stream(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "hello"}]},
        _decision(),
    )
    body = b"".join([chunk async for chunk in stream])
    assert b"data: ok" in body
    assert outcome.normal_completion
    assert len(fake.requests) == 2


@pytest.mark.asyncio
async def test_stream_skips_many_empty_chunks_without_recursion(monkeypatch):
    fake = FakeClient([
        httpx.Response(200, stream=Chunks([*(b"" for _ in range(3000)), b"data: ok\n\n", b"data: [DONE]\n\n"])),
    ])

    async def get_client(_):
        return fake

    monkeypatch.setattr(providers, "_get_client", get_client)
    monkeypatch.setattr(providers, "provider_auth", lambda _: ("https://example.test", {}, {}, {429, 500, 503}))
    providers.reload_runtime()
    stream, _, outcome = await providers.prepare_stream(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "hello"}]},
        _decision(),
    )
    body = b"".join([chunk async for chunk in stream])
    assert b"data: ok" in body
    assert outcome.normal_completion


@pytest.mark.asyncio
async def test_failed_response_stream_does_not_persist_route(monkeypatch):
    calls = []
    monkeypatch.setattr(main_module, "_remember_response_route", lambda *a, **kw: calls.append((a, kw)) or True)
    principal = main_module.Principal("codex", "fingerprint")
    decision = _decision("写一个普通 Python 函数")
    actual = decision.candidate_scores[0]
    outcome = providers.StreamOutcome(failed=True, error="broken")

    async def source():
        yield b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_failed"}}\n\n'
        yield b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_failed"}}\n\n'

    _ = b"".join([
        chunk async for chunk in main_module._capture_response_route_stream(
            source(), principal, decision, actual, outcome
        )
    ])
    assert calls == []


def test_safety_identifier_is_hashed_and_original_identity_is_not_forwarded(monkeypatch):
    monkeypatch.setitem(settings.providers["cloud_primary"], "supports_safety_identifier", True)
    selected = _decision().candidate_scores[0]
    raw = "codex:super-secret-fingerprint"
    prepared = providers._prepare_payload(
        "/v1/responses",
        {"model": "auto", "input": "hello"},
        selected,
        safety_identifier=raw,
    )
    assert prepared["safety_identifier"] != raw
    assert len(prepared["safety_identifier"]) == 64
    assert raw not in json.dumps(prepared)


def test_untrusted_request_id_is_replaced(monkeypatch):
    monkeypatch.setattr(settings, "allow_unauthenticated", True)
    monkeypatch.setattr(settings, "api_key", "")
    with TestClient(app) as client:
        response = client.get("/health", headers={"X-Request-ID": "bad request id with spaces"})
    assert response.status_code == 200
    assert response.headers["x-request-id"].startswith("amgreq_")
    assert response.headers["x-request-id"] != "bad request id with spaces"


@pytest.mark.asyncio
async def test_first_sse_error_is_detected_even_when_raw_chunk_contains_more_events(monkeypatch):
    combined = (
        b'event: error\ndata: {"error":{"code":"busy"}}\n\n'
        b'data: should-not-leak-from-failed-attempt\n\n'
    )
    fake = FakeClient([
        httpx.Response(200, stream=Chunks([combined])),
        httpx.Response(200, stream=Chunks([b"data: ok\n\n", b"data: [DONE]\n\n"])),
    ])

    async def get_client(_):
        return fake

    monkeypatch.setattr(providers, "_get_client", get_client)
    monkeypatch.setattr(providers, "provider_auth", lambda _: ("https://example.test", {}, {}, {429, 500, 503}))
    providers.reload_runtime()
    stream, _, outcome = await providers.prepare_stream(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "hello"}]},
        _decision(),
    )
    body = b"".join([chunk async for chunk in stream])
    assert b"should-not-leak" not in body
    assert b"data: ok" in body
    assert outcome.normal_completion


@pytest.mark.asyncio
async def test_stream_without_terminal_marker_is_failed_not_reported_healthy(monkeypatch):
    fake = FakeClient([
        httpx.Response(200, stream=Chunks([b"data: partial\n\n"])),
    ])

    async def get_client(_):
        return fake

    monkeypatch.setattr(providers, "_get_client", get_client)
    monkeypatch.setattr(providers, "provider_auth", lambda _: ("https://example.test", {}, {}, {429, 500, 503}))
    providers.reload_runtime()
    stream, _, outcome = await providers.prepare_stream(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "hello"}]},
        _decision(),
    )
    body = b"".join([chunk async for chunk in stream])
    assert b"data: partial" in body
    assert b"upstream_stream_error" in body
    assert outcome.failed
    assert not outcome.normal_completion


@pytest.mark.asyncio
async def test_midstream_error_event_marks_failure_and_never_switches_model(monkeypatch):
    fake = FakeClient([
        httpx.Response(
            200,
            stream=Chunks([
                b"data: first\n\n",
                b'event: error\ndata: {"error":{"message":"rate limit"}}\n\n',
                b"data: must-not-be-forwarded\n\n",
            ]),
        ),
        httpx.Response(200, stream=Chunks([b"data: fallback\n\n", b"data: [DONE]\n\n"])),
    ])

    async def get_client(_):
        return fake

    monkeypatch.setattr(providers, "_get_client", get_client)
    monkeypatch.setattr(providers, "provider_auth", lambda _: ("https://example.test", {}, {}, {429, 500, 503}))
    providers.reload_runtime()
    stream, _, outcome = await providers.prepare_stream(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "hello"}]},
        _decision(),
    )
    body = b"".join([chunk async for chunk in stream])
    assert b"data: first" in body
    assert b"event: error" in body
    assert b"must-not-be-forwarded" not in body
    assert b"fallback" not in body
    assert outcome.failed
    assert len(fake.requests) == 1


@pytest.mark.asyncio
async def test_half_open_probe_does_not_retry_same_candidate(monkeypatch):
    fake = FakeClient([
        httpx.Response(503, json={"error": {"message": "still down"}}),
        httpx.Response(200, json={"id": "fallback-ok", "choices": []}),
    ])

    async def get_client(_):
        return fake

    async def half_open(_):
        return True

    monkeypatch.setattr(providers, "_get_client", get_client)
    monkeypatch.setattr(providers, "provider_auth", lambda _: ("https://example.test", {}, {}, {429, 500, 503}))
    monkeypatch.setattr(providers.circuits, "acquire", half_open)
    providers.reload_runtime()
    # reload_runtime resets circuit state but does not replace the monkeypatched method.
    data, actual = await providers.proxy_json(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "hello"}]},
        _decision(),
    )
    assert data["id"] == "fallback-ok"
    assert len(fake.requests) == 2
    sent_models = [json.loads(request.content)["model"] for request in fake.requests]
    assert sent_models[0] != sent_models[1]
    assert actual.upstream_model == sent_models[1]
