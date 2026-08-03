from __future__ import annotations

import httpx
import pytest

from app import providers
from app.selector import select_route
from app.task_analysis import analyze_rules, extract_request_context


def decision():
    payload = {"messages": [{"role": "user", "content": "分析这个较复杂的 Python 报错并给出修复代码"}]}
    item = analyze_rules(extract_request_context(payload, "chat"))
    return select_route("auto", item, "chat_completions", {})


class BreakAfterFirst(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"data: first\n\n"
        raise httpx.ReadError("stream broke")


class FailBeforeFirst(httpx.AsyncByteStream):
    async def __aiter__(self):
        if False:
            yield b""
        raise httpx.ReadError("failed before first chunk")

class SuccessStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"data: ok\n\n"
        yield b"data: [DONE]\n\n"


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.send_count = 0

    def build_request(self, method, url, headers=None, params=None, json=None):
        return httpx.Request(method, url, headers=headers, params=params, json=json)

    async def send(self, request, stream=False):
        self.send_count += 1
        response = self.responses.pop(0)
        response.request = request
        return response


@pytest.mark.asyncio
async def test_stream_never_mixes_fallback_after_bytes_are_selected(monkeypatch):
    fake = FakeClient([httpx.Response(200, stream=BreakAfterFirst())])

    async def get_client(_):
        return fake

    monkeypatch.setattr(providers, "_get_client", get_client)
    monkeypatch.setattr(providers, "provider_auth", lambda _: ("https://example.test", {}, {}, {429, 500, 503}))
    providers.reload_runtime()
    iterator, actual, outcome = await providers.prepare_stream(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "test"}], "stream": True},
        decision(),
    )
    chunks = [chunk async for chunk in iterator]
    joined = b"".join(chunks)
    assert actual.model_alias == "economy"
    assert b"data: first" in joined
    assert b"upstream_stream_error" in joined
    assert joined.endswith(b"data: [DONE]\n\n")
    assert fake.send_count == 1


@pytest.mark.asyncio
async def test_stream_can_fallback_before_any_stream_is_selected(monkeypatch):
    fake = FakeClient([
        httpx.Response(503, json={"error": {"message": "busy"}}),
        httpx.Response(200, stream=SuccessStream()),
    ])

    async def get_client(_):
        return fake

    monkeypatch.setattr(providers, "_get_client", get_client)
    monkeypatch.setattr(providers, "provider_auth", lambda _: ("https://example.test", {}, {}, {429, 500, 503}))
    providers.reload_runtime()
    iterator, actual, outcome = await providers.prepare_stream(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "test"}], "stream": True},
        decision(),
    )
    joined = b"".join([chunk async for chunk in iterator])
    assert b"data: ok" in joined
    assert actual.model_alias == "economy"  # retry the same safe candidate before model fallback
    assert fake.send_count == 2


def test_endpoint_url_accepts_base_with_or_without_v1():
    assert providers._endpoint_url("https://example.test", "/v1/responses") == "https://example.test/v1/responses"
    assert providers._endpoint_url("https://example.test/v1", "/v1/responses") == "https://example.test/v1/responses"


def test_provider_auth_rotates_across_multiple_configured_api_keys(monkeypatch):
    monkeypatch.setitem(
        providers.settings.providers,
        "multi_api",
        {
            "auth_required": True,
            "base_url": "https://example.test/v1",
            "api_key_envs": ["TEST_API_KEY_1", "TEST_API_KEY_2", "TEST_API_KEY_3"],
        },
    )
    monkeypatch.setenv("TEST_API_KEY_1", "key-one")
    monkeypatch.delenv("TEST_API_KEY_2", raising=False)
    monkeypatch.setenv("TEST_API_KEY_3", "key-three")
    providers.reload_runtime()

    first = providers.provider_auth("multi_api")[1]["Authorization"]
    second = providers.provider_auth("multi_api")[1]["Authorization"]
    third = providers.provider_auth("multi_api")[1]["Authorization"]

    assert [first, second, third] == ["Bearer key-one", "Bearer key-three", "Bearer key-one"]
    assert providers.provider_available("multi_api") is True


def test_prepare_payload_preserves_business_metadata_and_maps_output_limit():
    selected = decision().candidate_scores[0]
    payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "test"}],
        "metadata": {"tenant": "research"},
        "max_tokens": 1234,
        "amg": {"profile": "quality"},
    }
    prepared = providers._prepare_payload("/v1/chat/completions", payload, selected)
    assert prepared["metadata"] == {"tenant": "research"}
    assert prepared["max_completion_tokens"] == 1234
    assert "max_tokens" not in prepared
    assert "amg" not in prepared


@pytest.mark.asyncio
async def test_stream_can_fallback_when_200_stream_fails_before_first_chunk(monkeypatch):
    fake = FakeClient([
        httpx.Response(200, stream=FailBeforeFirst()),
        httpx.Response(200, stream=SuccessStream()),
    ])

    async def get_client(_):
        return fake

    monkeypatch.setattr(providers, "_get_client", get_client)
    monkeypatch.setattr(providers, "provider_auth", lambda _: ("https://example.test", {}, {}, {429, 500, 503}))
    providers.reload_runtime()
    iterator, actual, outcome = await providers.prepare_stream(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "test"}], "stream": True},
        decision(),
    )
    joined = b"".join([chunk async for chunk in iterator])
    assert b"data: ok" in joined
    assert actual.model_alias == "economy"  # retry the same safe candidate before model fallback
    assert fake.send_count == 2
