from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass
from typing import Literal

from fastapi import HTTPException

from .config import settings

Role = Literal["client", "admin"]
KEY_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class AuthConfigurationError(RuntimeError):
    """Raised when gateway identity configuration is malformed."""


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise AuthConfigurationError(f"Duplicate AMG_API_KEYS identity: {key!r}")
        result[key] = value
    return result


def _validate_identity(name_raw: object, record: object) -> tuple[str, str, Role]:
    name = str(name_raw).strip()
    if not KEY_NAME_RE.fullmatch(name):
        raise AuthConfigurationError(f"Invalid AMG_API_KEYS identity name: {name!r}")
    if isinstance(record, str):
        key = record.strip()
        role: Role = "client"
    elif isinstance(record, dict):
        key = str(record.get("key", "")).strip()
        role_raw = str(record.get("role", "client")).strip().lower()
        if role_raw not in {"client", "admin"}:
            raise AuthConfigurationError(f"Invalid role for AMG_API_KEYS identity {name!r}")
        role = role_raw  # type: ignore[assignment]
    else:
        raise AuthConfigurationError(f"Invalid record for AMG_API_KEYS identity {name!r}")
    if not key or any(ch in key for ch in "\r\n"):
        raise AuthConfigurationError(f"Invalid secret for AMG_API_KEYS identity {name!r}")
    return name, key, role


@dataclass(frozen=True)
class Principal:
    name: str
    fingerprint: str
    role: Role = "client"

    @property
    def owner_id(self) -> str:
        return f"{self.name}:{self.fingerprint}"

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _load_key_records() -> dict[str, tuple[str, Role]]:
    """Load named client/admin keys without ever logging secret values.

    Supported forms:
      AMG_API_KEYS='{"hermes":"key1","codex":"key2"}'
      AMG_API_KEYS='{"admin":{"key":"key3","role":"admin"}}'
      AMG_API_KEYS='hermes=key1,codex=key2'
      AMG_API_KEY='single-client-key' (legacy)
      AMG_ADMIN_API_KEY='single-admin-key'
    """
    result: dict[str, tuple[str, Role]] = {}
    raw = os.getenv("AMG_API_KEYS", "").strip()
    if raw:
        if raw.startswith("{") or raw.startswith("["):
            try:
                parsed = json.loads(raw, object_pairs_hook=_unique_json_object)
            except (json.JSONDecodeError, AuthConfigurationError) as exc:
                raise AuthConfigurationError("AMG_API_KEYS contains invalid JSON") from exc
            if not isinstance(parsed, dict):
                raise AuthConfigurationError("AMG_API_KEYS JSON must be an object")
            for name_raw, record in parsed.items():
                name, key, role = _validate_identity(name_raw, record)
                result[name] = (key, role)
        else:
            for item in raw.split(","):
                if "=" not in item:
                    raise AuthConfigurationError("AMG_API_KEYS CSV entries must use name=key")
                name_raw, value = item.split("=", 1)
                name, key, role = _validate_identity(name_raw, value)
                if name in result:
                    raise AuthConfigurationError(f"Duplicate AMG_API_KEYS identity: {name!r}")
                result[name] = (key, role)

    if settings.api_key:
        result.setdefault("default", (settings.api_key, "client"))
    admin_key = os.getenv("AMG_ADMIN_API_KEY", "").strip()
    if admin_key:
        if any(ch in admin_key for ch in "\r\n"):
            raise AuthConfigurationError("AMG_ADMIN_API_KEY contains a newline")
        result.setdefault("admin", (admin_key, "admin"))
    return result


def configured_keys() -> dict[str, str]:
    """Return name->key for encryption-key derivation and readiness reporting."""
    return {name: record[0] for name, record in _load_key_records().items()}


def configured_key_roles() -> dict[str, Role]:
    return {name: record[1] for name, record in _load_key_records().items()}


def authenticate(authorization: str | None) -> Principal:
    try:
        keys = _load_key_records()
    except AuthConfigurationError as exc:
        raise HTTPException(503, "Gateway authentication configuration is invalid") from exc
    if not keys:
        if settings.allow_unauthenticated:
            return Principal(name="anonymous", fingerprint="anonymous", role="client")
        raise HTTPException(503, "Gateway authentication is not configured. Set AMG_API_KEY, AMG_API_KEYS, or AMG_ADMIN_API_KEY.")

    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing or invalid Bearer token", headers={"WWW-Authenticate": "Bearer"})
    supplied = authorization[7:]
    for name, (expected, role) in keys.items():
        if hmac.compare_digest(supplied, expected):
            return Principal(name=name, fingerprint=_fingerprint(expected), role=role)
    raise HTTPException(401, "Invalid gateway API key", headers={"WWW-Authenticate": "Bearer"})


def require_admin(principal: Principal) -> Principal:
    if not principal.is_admin:
        raise HTTPException(403, "Administrator key required")
    return principal
