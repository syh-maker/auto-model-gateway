from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.auth import AuthConfigurationError, configured_keys  # noqa: E402
from app.config import settings  # noqa: E402


def provider_credential_state(name: str, cfg: dict[str, Any]) -> tuple[bool, str]:
    if not cfg.get("auth_required", False):
        return True, "not required"
    env_names = [str(cfg.get("api_key_env", "")).strip()]
    env_names.extend(str(value).strip() for value in cfg.get("api_key_envs", []))
    env_names = list(dict.fromkeys(value for value in env_names if value))
    present_count = sum(bool(os.getenv(env_name, "").strip()) for env_name in env_names)
    if cfg.get("api_key"):
        present_count += 1
    return bool(present_count), f"{present_count}/{len(env_names) or 1} configured credential(s)"


def endpoint_url(base: str, path: str) -> str:
    base = base.rstrip("/")
    if base.endswith("/v1") and path.startswith("/v1/"):
        return base + path[3:]
    return base + path


def online_models(name: str, cfg: dict[str, Any]) -> tuple[set[str] | None, str]:
    env_names = [str(cfg.get("api_key_env", "")).strip()]
    env_names.extend(str(value).strip() for value in cfg.get("api_key_envs", []))
    key = next((os.getenv(env_name, "").strip() for env_name in env_names if env_name and os.getenv(env_name, "").strip()), "")
    key = key or str(cfg.get("api_key", "")).strip()
    headers = {str(k): str(v) for k, v in cfg.get("headers", {}).items()}
    for header, env_name in cfg.get("env_headers", {}).items():
        value = os.getenv(str(env_name), "")
        if value:
            headers[str(header)] = value
    if key:
        headers[str(cfg.get("api_key_header", "Authorization"))] = f"{cfg.get('api_key_prefix', 'Bearer ')}{key}"
    params = {str(k): str(v) for k, v in cfg.get("query_params", {}).items()}
    url = endpoint_url(str(cfg["base_url"]), "/v1/models")
    try:
        with httpx.Client(timeout=10.0, follow_redirects=False) as client:
            response = client.get(url, headers=headers, params=params)
        if response.status_code >= 400:
            return None, f"HTTP {response.status_code}"
        data = response.json()
        items = data.get("data", []) if isinstance(data, dict) else []
        ids = {
            str(item.get("id"))
            for item in items
            if isinstance(item, dict) and item.get("id")
        }
        return ids, f"{len(ids)} model(s)"
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        return None, type(exc).__name__


def build_report(online: bool, allow_no_upstream: bool = False) -> tuple[dict[str, Any], bool]:
    warnings = list(settings.security_warnings())
    errors: list[str] = []
    provider_report: dict[str, Any] = {}

    try:
        keys = configured_keys()
    except AuthConfigurationError as exc:
        keys = {}
        errors.append(f"Invalid gateway authentication configuration: {exc}")
    if not keys and not settings.allow_unauthenticated:
        errors.append("No gateway client key is configured")

    used_providers = {
        cfg["provider"]
        for cfg in settings.models.values()
        if cfg.get("selectable", True)
    }
    available_aliases: list[str] = []
    for name, cfg in settings.providers.items():
        credential_ok, credential_note = provider_credential_state(name, cfg)
        item: dict[str, Any] = {
            "credential_ready": credential_ok,
            "credential_note": credential_note,
            "base_url": cfg["base_url"],
        }
        if credential_ok and name in used_providers:
            available_aliases.extend(
                alias for alias, model in settings.models.items()
                if model.get("selectable", True) and model["provider"] == name
            )
        if online and credential_ok:
            ids, note = online_models(name, cfg)
            item["online_check"] = note
            if ids is not None:
                configured = {
                    str(model["model"])
                    for model in settings.models.values()
                    if model["provider"] == name
                }
                item["configured_models_missing_from_catalog"] = sorted(configured - ids)
                if configured - ids:
                    warnings.append(
                        f"Provider {name}: configured model IDs not returned by /v1/models: {sorted(configured - ids)}"
                    )
            elif name in used_providers:
                warnings.append(f"Provider {name}: online model check failed ({note})")
        provider_report[name] = item

    default_profile = str(settings.router.get("default_profile", "balanced"))
    default_profile_aliases = [
        alias for alias in settings.profiles.get(default_profile, {}).get("models", [])
        if alias in settings.models and settings.models[alias].get("selectable", True)
    ]
    default_profile_available = [alias for alias in default_profile_aliases if alias in available_aliases]
    if not default_profile_available:
        message = f"No model in default profile {default_profile!r} has a configured provider credential"
        if allow_no_upstream:
            warnings.append(message + "; configure an upstream before starting the gateway")
        else:
            errors.append(message)

    classifier_cfg = settings.router.get("classifier", {})
    classifier_alias = classifier_cfg.get("model")
    if classifier_cfg.get("mode") == "hybrid" and classifier_alias in settings.models:
        provider = settings.models[classifier_alias]["provider"]
        ready, _ = provider_credential_state(provider, settings.providers[provider])
        if not ready:
            warnings.append("Hybrid classifier credential is missing; deterministic rules will be used")

    try:
        settings.pending_db.parent.mkdir(parents=True, exist_ok=True)
        probe = settings.pending_db.parent / ".amg-write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        pending_writable = True
    except OSError as exc:
        pending_writable = False
        errors.append(f"Pending database directory is not writable: {exc}")

    report = {
        "version": "1.0.0",
        "config_path": str(settings.path),
        "pending_db": str(settings.pending_db),
        "pending_directory_writable": pending_writable,
        "gateway_key_names": sorted(keys),
        "allow_unauthenticated": settings.allow_unauthenticated,
        "providers": provider_report,
        "selectable_models": [name for name, cfg in settings.models.items() if cfg.get("selectable", True)],
        "available_models": sorted(set(available_aliases)),
        "default_profile": default_profile,
        "default_profile_models": default_profile_aliases,
        "default_profile_available_models": default_profile_available,
        "warnings": warnings,
        "errors": errors,
    }
    return report, not errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Auto Model Gateway configuration")
    parser.add_argument("--online", action="store_true", help="Query each configured provider's /v1/models endpoint")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser.add_argument(
        "--allow-no-upstream",
        action="store_true",
        help="Treat a missing default-profile upstream credential as a setup warning instead of an error",
    )
    args = parser.parse_args()

    report, ok = build_report(args.online, allow_no_upstream=args.allow_no_upstream)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("Auto Model Gateway doctor")
        print(f"Config: {report['config_path']}")
        print(f"Pending DB: {report['pending_db']} (writable={report['pending_directory_writable']})")
        print(f"Gateway keys: {', '.join(report['gateway_key_names']) or '<none>'}")
        print(
            f"Default profile: {report['default_profile']} "
            f"(available={report['default_profile_available_models'] or '<none>'})"
        )
        for name, item in report["providers"].items():
            suffix = f", online={item.get('online_check')}" if args.online else ""
            print(f"Provider {name}: credential_ready={item['credential_ready']}{suffix}")
        for warning in report["warnings"]:
            print(f"[WARN] {warning}")
        for error in report["errors"]:
            print(f"[ERROR] {error}")
        print("Result:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
