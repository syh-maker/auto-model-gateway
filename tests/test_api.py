from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import settings
from app import main as main_module
from app.auth import Principal
from app.main import app, pending_store
from app.pending_store import PendingStore
from app.selector import select_route
from app.task_analysis import analyze_rules, extract_request_context


def client(monkeypatch) -> TestClient:
    monkeypatch.setattr(settings, "allow_unauthenticated", True)
    monkeypatch.setattr(settings, "api_key", "")
    # API tests stop before upstream execution; mark the primary API auth optional so the
    # route can be selected without making a network request.
    monkeypatch.setitem(settings.providers["cloud_primary"], "auth_required", False)
    return TestClient(app)


def test_health_and_models(monkeypatch):
    with client(monkeypatch) as c:
        health = c.get("/health")
        assert health.status_code == 200
        assert health.json()["version"] == "1.0.0"
        models = c.get("/v1/models")
        assert models.status_code == 200
        ids = [item["id"] for item in models.json()["data"]]
        assert ids == ["auto", "auto-cheap", "auto-balanced", "auto-quality", "auto-frontier-only"]


def test_models_minimal_mode_exposes_only_auto_profiles(monkeypatch):
    monkeypatch.setitem(settings.runtime, "model_catalog_mode", "minimal")
    with client(monkeypatch) as c:
        response = c.get("/v1/models")
    assert response.status_code == 200
    ids = [item["id"] for item in response.json()["data"]]
    assert ids == ["auto", "auto-cheap", "auto-balanced", "auto-quality", "auto-frontier-only"]


def test_validation_errors_use_chat_api_shape(monkeypatch):
    with client(monkeypatch) as c:
        response = c.post("/v1/chat/completions", json={"model": "auto"})
        assert response.status_code == 422
        assert response.json()["error"]["type"] == "invalid_request_error"


def test_actual_body_size_is_enforced(monkeypatch):
    monkeypatch.setattr(settings, "max_request_bytes", 100)
    with client(monkeypatch) as c:
        response = c.post(
            "/v1/chat/completions",
            content=b"{" + b"x" * 200 + b"}",
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 413
        assert response.json()["error"]["type"] == "request_too_large"


def test_high_risk_request_returns_desktop_friendly_confirmation(monkeypatch):
    with client(monkeypatch) as c:
        response = c.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": "在生产服务器执行 sudo rm -rf /var/lib/mysql 并重装系统"}],
                "tools": [{"type": "local_shell"}],
            },
        )
        assert response.status_code == 200
        data = response.json()
        assert data["router"]["status"] == "confirmation_required"
        assert data["router"]["request_id"].startswith("amg_")
        assert "确认 amg_" in data["choices"][0]["message"]["content"]
        pending_store.complete(data["router"]["request_id"], "anonymous:anonymous")


def test_classify_endpoint_does_not_require_upstream_when_classifier_key_missing(monkeypatch):
    monkeypatch.delenv("PRIMARY_API_KEY", raising=False)
    with client(monkeypatch) as c:
        response = c.post(
            "/v1/router/classify",
            json={"model": "auto", "messages": [{"role": "user", "content": "写一个普通 Python 函数"}]},
        )
        assert response.status_code == 200
        assert response.json()["model_alias"] in {"economy", "balanced"}


def test_unsafe_downgrade_is_rejected_and_pending_request_is_released(monkeypatch):
    with client(monkeypatch) as c:
        created = c.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": "在生产服务器执行 sudo rm -rf /var/lib/mysql 并重装系统"}],
                "tools": [{"type": "local_shell"}],
            },
        ).json()
        request_id = created["router"]["request_id"]
        response = c.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": f"降级 {request_id}"}],
            },
        )
        assert response.status_code == 409
        assert "安全门槛" in response.json()["error"]["message"]
        # Failure must release the processing claim so the owner can choose another action.
        item = pending_store.claim(request_id, "anonymous:anonymous")
        assert item["request_id"] == request_id
        pending_store.complete(request_id, "anonymous:anonymous")


def test_unknown_previous_response_id_is_rejected_in_auto_mode(monkeypatch):
    with client(monkeypatch) as c:
        response = c.post(
            "/v1/responses",
            json={
                "model": "auto",
                "previous_response_id": "resp_unknown_route",
                "input": "继续",
            },
        )
        assert response.status_code == 409
        assert "Unknown previous_response_id" in response.json()["error"]["message"]


def test_previous_response_auto_route_is_pinned(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "store_secret", "affinity-secret")
    store = PendingStore(tmp_path / "affinity.sqlite3")
    monkeypatch.setattr(main_module, "pending_store", store)
    principal = Principal("codex", "fingerprint")
    store.save_response_route(
        "resp_affinity",
        principal.owner_id,
        {
            "model_alias": "balanced",
            "reasoning_effort": "medium",
            "provider": "cloud_primary",
            "upstream_model": "gpt-5.6-terra",
            "chain_tokens": 5000,
        },
        __import__("time").time() + 60,
    )
    model, state = main_module._conversation_affinity(
        "auto:cheap",
        {"previous_response_id": "resp_affinity"},
        principal,
        {},
    )
    assert model == "balanced@medium"
    assert state["chain_tokens"] == 5000


def test_previous_response_manual_route_change_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "store_secret", "affinity-secret")
    store = PendingStore(tmp_path / "affinity2.sqlite3")
    monkeypatch.setattr(main_module, "pending_store", store)
    principal = Principal("codex", "fingerprint")
    store.save_response_route(
        "resp_affinity2",
        principal.owner_id,
        {
            "model_alias": "balanced",
            "reasoning_effort": "medium",
            "provider": "cloud_primary",
            "upstream_model": "gpt-5.6-terra",
            "chain_tokens": 5000,
        },
        __import__("time").time() + 60,
    )
    from fastapi import HTTPException
    import pytest
    with pytest.raises(HTTPException) as exc:
        main_module._conversation_affinity(
            "frontier@high",
            {"previous_response_id": "resp_affinity2"},
            principal,
            {},
        )
    assert exc.value.status_code == 409


def test_response_stream_route_capture_handles_split_sse(monkeypatch, tmp_path):
    import asyncio

    monkeypatch.setattr(settings, "store_secret", "stream-route-secret")
    store = PendingStore(tmp_path / "stream-route.sqlite3")
    monkeypatch.setattr(main_module, "pending_store", store)
    principal = Principal("codex", "fingerprint")
    assessment = analyze_rules(
        extract_request_context({"input": "写一个普通 Python 函数"}, "responses")
    )
    decision = select_route("auto", assessment, "responses", {})
    actual = decision.candidate_scores[0]

    async def source():
        yield b'event: response.created\r\ndata: {"type":"response.created","response":{"id":"resp_split"}}\r\n'
        yield b'\r\nevent: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_split","usage":{"total_tokens":4321}}}\n\n'

    async def consume():
        outcome = main_module.StreamOutcome(normal_completion=True)
        return b"".join([
            chunk async for chunk in main_module._capture_response_route_stream(
                source(), principal, decision, actual, outcome
            )
        ])

    joined = asyncio.run(consume())
    assert b"response.created" in joined
    state = store.get_response_route("resp_split", principal.owner_id)
    assert state["model_alias"] == actual.model_alias
    assert state["chain_tokens"] == 4321


def test_ready_requires_a_model_in_default_profile(monkeypatch):
    monkeypatch.setattr(settings, "allow_unauthenticated", True)
    monkeypatch.setattr(settings, "api_key", "")
    monkeypatch.setitem(settings.providers["cloud_primary"], "auth_required", True)
    monkeypatch.delenv("PRIMARY_API_KEY", raising=False)
    # Ollama remains credential-free, but it is not part of the default balanced profile.
    with TestClient(app) as c:
        response = c.get("/ready")
    assert response.status_code == 503
    data = response.json()
    assert data["default_profile"] == "balanced"
    assert data["default_profile_available_models"] == []
    assert "local" in data["available_models"]


def test_stream_route_state_is_not_written_for_every_sse_event(monkeypatch):
    import asyncio

    calls = []
    monkeypatch.setattr(main_module, "_remember_response_route", lambda *args, **kwargs: calls.append((args, kwargs)) or True)
    principal = Principal("codex", "fingerprint")
    assessment = analyze_rules(extract_request_context({"input": "写一个函数"}, "responses"))
    decision = select_route("auto", assessment, "responses", {})
    actual = decision.candidate_scores[0]

    async def source():
        yield b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_many"}}\n\n'
        for index in range(5):
            yield f'event: response.output_text.delta\ndata: {{"type":"response.output_text.delta","delta":"{index}"}}\n\n'.encode()
        yield b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_many","usage":{"total_tokens":222}}}\n\n'

    async def consume():
        outcome = main_module.StreamOutcome(normal_completion=True)
        return b"".join([
            chunk async for chunk in main_module._capture_response_route_stream(
                source(), principal, decision, actual, outcome
            )
        ])

    asyncio.run(consume())
    assert len(calls) == 1  # persisted only after clean completion, with final usage


def test_models_list_in_minimal_mode_contains_only_auto_profiles(monkeypatch):
    with client(monkeypatch) as c:
        response = c.get("/v1/models")
    assert response.status_code == 200
    ids = [item["id"] for item in response.json()["data"]]
    assert ids == ["auto", "auto-cheap", "auto-balanced", "auto-quality", "auto-frontier-only"]


def test_response_route_persistence_failure_does_not_fail_completed_response(monkeypatch):

    principal = Principal("codex", "fingerprint")
    assessment = analyze_rules(extract_request_context({"input": "写一个普通 Python 函数"}, "responses"))
    decision = select_route("auto", assessment, "responses", {})
    actual = decision.candidate_scores[0]

    def fail(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(main_module.pending_store, "save_response_route", fail)
    assert main_module._remember_response_route("resp_done", principal, decision, actual, 1234) is False


async def _noop_sleep(_seconds: float):
    return None


def test_complete_after_execution_retries_transient_store_failure(monkeypatch):
    import asyncio

    calls = {"n": 0}

    def flaky(_request_id, _owner):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("database is locked")

    monkeypatch.setattr(main_module.pending_store, "complete", flaky)
    monkeypatch.setattr(main_module.asyncio, "sleep", _noop_sleep)
    assert asyncio.run(main_module._complete_after_execution("amg_retry", "owner:key")) is True
    assert calls["n"] == 3


def test_complete_after_execution_does_not_forge_upstream_failure(monkeypatch):
    import asyncio

    def fail(_request_id, _owner):
        raise RuntimeError("disk unavailable")

    monkeypatch.setattr(main_module.pending_store, "complete", fail)
    monkeypatch.setattr(main_module.asyncio, "sleep", _noop_sleep)
    assert asyncio.run(main_module._complete_after_execution("amg_done", "owner:key")) is False


def test_cancel_store_failure_releases_claim(monkeypatch):
    import asyncio
    from fastapi import HTTPException

    released = {"value": False}

    def fail_cancel(_request_id, _owner):
        raise RuntimeError("database locked")

    def release(_request_id, _owner, **_kwargs):
        released["value"] = True

    monkeypatch.setattr(main_module.pending_store, "cancel", fail_cancel)
    monkeypatch.setattr(main_module.pending_store, "release", release)
    item = {"request_id": "amg_cancel", "owner": "owner:key"}
    principal = Principal("owner", "key")
    import pytest
    with pytest.raises(HTTPException) as exc:
        asyncio.run(main_module._execute_claimed(item, "cancel", principal))
    assert exc.value.status_code == 503
    assert released["value"] is True


def test_responses_null_input_is_rejected(monkeypatch):
    with client(monkeypatch) as c:
        response = c.post("/v1/responses", json={"model": "auto", "input": None})
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_classify_endpoint_validates_request_shape(monkeypatch):
    with client(monkeypatch) as c:
        response = c.post("/v1/router/classify", json={"model": "auto", "messages": []})
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_invalid_namespaced_router_options_are_rejected(monkeypatch):
    with client(monkeypatch) as c:
        top = c.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": "你好"}], "amg": "quality"},
        )
        nested = c.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": "你好"}], "metadata": {"amg": "quality"}},
        )
    assert top.status_code == 400
    assert nested.status_code == 400


def test_chat_confirmation_stream_is_valid_sse(monkeypatch):
    with client(monkeypatch) as c:
        response = c.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "stream": True,
                "messages": [{"role": "user", "content": "在生产服务器执行 sudo rm -rf /var/lib/mysql"}],
                "tools": [{"type": "local_shell"}],
            },
        )
    assert response.status_code == 200
    assert "confirmation_required" in response.text
    assert response.text.rstrip().endswith("data: [DONE]")
    request_id = __import__("re").search(r"amg_[0-9a-f]+", response.text).group(0)
    pending_store.complete(request_id, "anonymous:anonymous")


def test_responses_confirmation_stream_contains_completed_event(monkeypatch):
    with client(monkeypatch) as c:
        response = c.post(
            "/v1/responses",
            json={
                "model": "auto",
                "stream": True,
                "input": "在生产服务器执行 sudo rm -rf /var/lib/mysql",
                "tools": [{"type": "local_shell"}],
            },
        )
    assert response.status_code == 200
    assert "event: response.completed" in response.text
    assert "confirmation_required" in response.text
    request_id = __import__("re").search(r"amg_[0-9a-f]+", response.text).group(0)
    pending_store.complete(request_id, "anonymous:anonymous")


def test_chunked_body_limit_stops_before_unbounded_buffering(monkeypatch):
    monkeypatch.setattr(settings, "max_request_bytes", 64)

    def chunks():
        yield b'{"model":"auto","messages":['
        yield b'x' * 80
        yield b']}'

    with client(monkeypatch) as c:
        response = c.post(
            "/v1/chat/completions",
            content=chunks(),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 413
    assert response.json()["error"]["type"] == "request_too_large"


def test_health_does_not_disclose_configuration(monkeypatch):
    with client(monkeypatch) as c:
        payload = c.get("/health").json()
    assert payload == {"status": "ok", "version": "1.0.0"}
