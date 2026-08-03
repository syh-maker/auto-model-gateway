from __future__ import annotations

import copy
import json
import time
from pathlib import Path

import pytest
import yaml
from fastapi import HTTPException

from app import auth
from app.config import ConfigError, Settings, settings
from app.pending_store import PendingForbidden, PendingStore, PendingStoreError
from app.schemas import RouteDecision
from app.selector import select_route
from app.task_analysis import analyze_rules, extract_request_context


def make_decision() -> RouteDecision:
    payload = {"messages": [{"role": "user", "content": "在生产服务器执行 sudo rm -rf /tmp/demo"}], "tools": [{"type": "local_shell"}]}
    item = analyze_rules(extract_request_context(payload, "chat"))
    return select_route("auto", item, "chat_completions", {})


def test_named_api_keys_and_constant_time_auth(monkeypatch):
    monkeypatch.setenv("AMG_API_KEYS", json.dumps({"hermes": "key-hermes", "codex": "key-codex"}))
    monkeypatch.setattr(settings, "api_key", "")
    principal = auth.authenticate("Bearer key-codex")
    assert principal.name == "codex"
    assert principal.owner_id.startswith("codex:")
    with pytest.raises(HTTPException) as exc:
        auth.authenticate("Bearer wrong")
    assert exc.value.status_code == 401


def test_auth_fails_closed_without_keys(monkeypatch):
    monkeypatch.delenv("AMG_API_KEYS", raising=False)
    monkeypatch.setattr(settings, "api_key", "")
    monkeypatch.setattr(settings, "allow_unauthenticated", False)
    with pytest.raises(HTTPException) as exc:
        auth.authenticate(None)
    assert exc.value.status_code == 503


def test_explicit_keyless_development_mode(monkeypatch):
    monkeypatch.delenv("AMG_API_KEYS", raising=False)
    monkeypatch.setattr(settings, "api_key", "")
    monkeypatch.setattr(settings, "allow_unauthenticated", True)
    assert auth.authenticate(None).name == "anonymous"


def test_pending_store_owner_binding_and_release(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "store_secret", "test-store-secret")
    store = PendingStore(tmp_path / "pending.sqlite3")
    decision = make_decision()
    store.save("amg_test", "hermes:abc", "chat", {"messages": []}, decision, time.time() + 60)
    with pytest.raises(PendingForbidden):
        store.claim("amg_test", "codex:def")
    item = store.claim("amg_test", "hermes:abc")
    assert item["request_id"] == "amg_test"
    store.release("amg_test", "hermes:abc")
    assert store.claim("amg_test", "hermes:abc")["api"] == "chat"


def test_pending_store_secret_change_does_not_leave_processing_lock(tmp_path: Path, monkeypatch):
    path = tmp_path / "pending.sqlite3"
    monkeypatch.setattr(settings, "store_secret", "first-secret")
    first = PendingStore(path)
    decision = make_decision()
    first.save("amg_secret", "owner:key", "chat", {"messages": []}, decision, time.time() + 60)

    monkeypatch.setattr(settings, "store_secret", "second-secret")
    second = PendingStore(path)
    with pytest.raises(PendingStoreError, match="cannot be decrypted"):
        second.claim("amg_secret", "owner:key")
    with second._connection() as conn:  # regression check: failed decrypt must not claim the row
        state = conn.execute("SELECT state FROM pending_requests WHERE request_id='amg_secret'").fetchone()["state"]
    assert state == "pending"


def test_invalid_config_is_rejected(tmp_path: Path, monkeypatch):
    data = copy.deepcopy(settings.data)
    data["models"]["economy"]["max_output_tokens"] = data["models"]["economy"]["context_window"] + 1
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("AMG_CONFIG", str(path))
    with pytest.raises(ConfigError, match="cannot exceed context_window"):
        Settings()


def test_pending_store_touch_refreshes_processing_lease(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "store_secret", "heartbeat-secret")
    store = PendingStore(tmp_path / "heartbeat.sqlite3")
    decision = make_decision()
    store.save("amg_heartbeat", "owner:key", "chat", {"messages": []}, decision, time.time() + 60)
    store.claim("amg_heartbeat", "owner:key")
    with store._connection() as conn:
        before = conn.execute(
            "SELECT lease_until FROM pending_requests WHERE request_id='amg_heartbeat'"
        ).fetchone()["lease_until"]
    time.sleep(0.01)
    assert store.touch("amg_heartbeat", "owner:key")
    with store._connection() as conn:
        after = conn.execute(
            "SELECT lease_until FROM pending_requests WHERE request_id='amg_heartbeat'"
        ).fetchone()["lease_until"]
    assert after > before


def test_response_route_state_is_encrypted_and_owner_bound(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "store_secret", "route-state-secret")
    store = PendingStore(tmp_path / "routes.sqlite3")
    state = {
        "model_alias": "balanced",
        "reasoning_effort": "medium",
        "provider": "cloud_primary",
        "upstream_model": "gpt-test",
        "chain_tokens": 1234,
    }
    store.save_response_route("resp_test", "hermes:abc", state, time.time() + 60)
    assert store.get_response_route("resp_test", "hermes:abc") == state
    with pytest.raises(PendingForbidden):
        store.get_response_route("resp_test", "codex:def")
    with store._connection() as conn:
        blob = conn.execute(
            "SELECT encrypted_blob FROM response_routes WHERE response_id='resp_test'"
        ).fetchone()["encrypted_blob"]
    assert b"gpt-test" not in blob


def test_response_route_same_id_isolated_per_owner(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "store_secret", "route-collision-secret")
    store = PendingStore(tmp_path / "route-collision.sqlite3")
    expiry = time.time() + 60
    store.save_response_route("resp_same", "hermes:a", {"model_alias": "economy"}, expiry)
    store.save_response_route("resp_same", "codex:b", {"model_alias": "frontier"}, expiry)
    assert store.get_response_route("resp_same", "hermes:a")["model_alias"] == "economy"
    assert store.get_response_route("resp_same", "codex:b")["model_alias"] == "frontier"


def test_pending_capacity_and_payload_size_limits(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "store_secret", "capacity-secret")
    monkeypatch.setitem(settings.runtime, "max_pending_confirmations", 1)
    monkeypatch.setitem(settings.runtime, "max_persisted_request_bytes", 12000)
    store = PendingStore(tmp_path / "capacity.sqlite3")
    decision = make_decision()
    store.save("amg_one", "owner:key", "chat", {"messages": []}, decision, time.time() + 60)
    with pytest.raises(PendingStoreError, match="capacity reached"):
        store.save("amg_two", "owner:key", "chat", {"messages": []}, decision, time.time() + 60)
    store.complete("amg_one", "owner:key")
    with pytest.raises(PendingStoreError, match="too large"):
        store.save(
            "amg_large",
            "owner:key",
            "chat",
            {"messages": [{"role": "user", "content": "x" * 20000}]},
            decision,
            time.time() + 60,
        )


def test_response_route_capacity_evicts_oldest(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "store_secret", "route-capacity-secret")
    monkeypatch.setitem(settings.runtime, "max_response_routes", 2)
    store = PendingStore(tmp_path / "route-capacity.sqlite3")
    expiry = time.time() + 60
    store.save_response_route("resp_1", "owner:key", {"n": 1}, expiry)
    time.sleep(0.01)
    store.save_response_route("resp_2", "owner:key", {"n": 2}, expiry)
    time.sleep(0.01)
    store.save_response_route("resp_3", "owner:key", {"n": 3}, expiry)
    assert store.get_response_route("resp_1", "owner:key") is None
    assert store.get_response_route("resp_2", "owner:key")["n"] == 2
    assert store.get_response_route("resp_3", "owner:key")["n"] == 3


def test_legacy_response_route_schema_is_migrated(tmp_path: Path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(settings, "store_secret", "legacy-migration-secret")
    path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE response_routes (
            response_id TEXT PRIMARY KEY,
            owner TEXT NOT NULL,
            encrypted_blob BLOB NOT NULL,
            expires_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    store = PendingStore(path)
    with store._connection() as migrated:
        rows = migrated.execute("PRAGMA table_info(response_routes)").fetchall()
    primary_key = [row["name"] for row in sorted(rows, key=lambda row: row["pk"]) if row["pk"]]
    assert primary_key == ["response_id", "owner"]


def test_runtime_response_field_validation_rejects_collisions(tmp_path: Path, monkeypatch):
    data = copy.deepcopy(settings.data)
    data.setdefault("runtime", {})["route_field_name"] = "usage"
    path = tmp_path / "bad-route-field.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("AMG_CONFIG", str(path))
    with pytest.raises(ConfigError, match="collides"):
        Settings()


def test_runtime_boolean_flags_must_be_real_booleans(tmp_path: Path, monkeypatch):
    data = copy.deepcopy(settings.data)
    data.setdefault("runtime", {})["expose_route_field"] = "false"
    path = tmp_path / "bad-bool.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("AMG_CONFIG", str(path))
    with pytest.raises(ConfigError, match="must be a boolean"):
        Settings()


def test_response_route_ciphertext_is_bound_to_owner(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "store_secret", "owner-aad-secret")
    store = PendingStore(tmp_path / "owner-aad.sqlite3")
    expiry = time.time() + 60
    store.save_response_route("resp_swap", "owner:a", {"model_alias": "economy"}, expiry)
    store.save_response_route("resp_swap", "owner:b", {"model_alias": "frontier"}, expiry)
    with store._connection() as conn:
        a_blob = conn.execute(
            "SELECT encrypted_blob FROM response_routes WHERE response_id=? AND owner=?",
            ("resp_swap", "owner:a"),
        ).fetchone()["encrypted_blob"]
        conn.execute(
            "UPDATE response_routes SET encrypted_blob=? WHERE response_id=? AND owner=?",
            (a_blob, "resp_swap", "owner:b"),
        )
    with pytest.raises(PendingStoreError, match="cannot be decrypted"):
        store.get_response_route("resp_swap", "owner:b")


def test_log_formatter_redacts_raw_environment_secrets(monkeypatch):
    import logging
    from app.observability import JsonFormatter

    secret = "unit-test-secret-value-1234567890"
    monkeypatch.setenv("PRIMARY_API_KEY", secret)
    record = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=f"upstream failed with {secret}",
        args=(),
        exc_info=None,
    )
    rendered = JsonFormatter().format(record)
    assert secret not in rendered
    assert "REDACTED" in rendered


def test_config_rejects_reserved_or_header_unsafe_model_alias(tmp_path: Path, monkeypatch):
    data = copy.deepcopy(settings.data)
    data["models"]["auto-evil"] = data["models"].pop("economy")
    for profile in data["profiles"].values():
        profile["models"] = ["auto-evil" if x == "economy" else x for x in profile["models"]]
    path = tmp_path / "bad-alias.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("AMG_CONFIG", str(path))
    with pytest.raises(ConfigError, match="reserved"):
        Settings()


def test_config_rejects_provider_url_credentials_or_query(tmp_path: Path, monkeypatch):
    data = copy.deepcopy(settings.data)
    data["providers"]["cloud_primary"]["base_url"] = "https://user:pass@example.test/v1?secret=x"
    path = tmp_path / "bad-provider-url.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("AMG_CONFIG", str(path))
    with pytest.raises(ConfigError, match="must not contain credentials"):
        Settings()


def test_provider_pool_limits_reject_boolean_values(tmp_path: Path, monkeypatch):
    data = copy.deepcopy(settings.data)
    data["providers"]["cloud_primary"]["max_connections"] = True
    path = tmp_path / "bad-pool-bool.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("AMG_CONFIG", str(path))
    with pytest.raises(ConfigError, match="must be an integer"):
        Settings()


def test_runtime_response_route_ttl_rejects_boolean_values(tmp_path: Path, monkeypatch):
    data = copy.deepcopy(settings.data)
    data.setdefault("runtime", {})["response_route_ttl_seconds"] = True
    path = tmp_path / "bad-ttl-bool.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("AMG_CONFIG", str(path))
    with pytest.raises(ConfigError, match="must be an integer"):
        Settings()


def test_malformed_json_api_keys_fail_closed(monkeypatch):
    monkeypatch.setenv("AMG_API_KEYS", '{"hermes":"key-one",}')
    monkeypatch.setattr(settings, "api_key", "")
    with pytest.raises(HTTPException) as exc:
        auth.authenticate("Bearer key-one")
    assert exc.value.status_code == 503
    assert "configuration is invalid" in str(exc.value.detail)


def test_duplicate_json_api_key_identities_fail_closed(monkeypatch):
    monkeypatch.setenv("AMG_API_KEYS", '{"hermes":"key-one","hermes":"key-two"}')
    monkeypatch.setattr(settings, "api_key", "")
    with pytest.raises(HTTPException) as exc:
        auth.authenticate("Bearer key-two")
    assert exc.value.status_code == 503
