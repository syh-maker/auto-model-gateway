from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml
from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

CAPABILITY_DIMENSIONS = {
    "general",
    "reasoning",
    "coding",
    "research",
    "tool_use",
    "agentic",
    "exactness",
    "instruction_following",
}
VALID_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
VALID_ENDPOINTS = {"chat_completions", "responses"}
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAX_CONFIG_BYTES = 2 * 1024 * 1024


class ConfigError(RuntimeError):
    pass


class UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate mapping keys.

    PyYAML normally keeps the last duplicate silently, which is dangerous for
    provider URLs, credentials, limits, and routing policy.
    """


def _construct_unique_mapping(loader: UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ConfigError(f"Duplicate YAML key: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"{label} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{label} must be numeric") from exc
    if not math.isfinite(number):
        raise ConfigError(f"{label} must be finite")
    return number


def _strict_positive_int(value: Any, label: str, *, minimum: int = 1, maximum: int | None = None) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{label} must be an integer")
    if isinstance(value, float) and not value.is_integer():
        raise ConfigError(f"{label} must be an integer")
    if isinstance(value, str) and not re.fullmatch(r"[+-]?\d+", value.strip()):
        raise ConfigError(f"{label} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(f"{label} must be an integer") from exc
    if number < minimum or (maximum is not None and number > maximum):
        expected = f"between {minimum} and {maximum}" if maximum is not None else f"at least {minimum}"
        raise ConfigError(f"{label} must be {expected}")
    return number


class Settings:
    def __init__(self) -> None:
        self.path = self._resolve_config_path()
        self.data = self._load_yaml(self.path)
        self.api_key = os.getenv("AMG_API_KEY", "").strip()
        self.store_secret = os.getenv("AMG_STORE_SECRET", "").strip()
        pending_raw = Path(os.getenv("AMG_PENDING_DB", "data/pending.sqlite3"))
        self.pending_db = pending_raw if pending_raw.is_absolute() else PROJECT_ROOT / pending_raw
        self.max_request_bytes = _strict_positive_int(
            os.getenv("AMG_MAX_REQUEST_BYTES", str(32 * 1024 * 1024)),
            "AMG_MAX_REQUEST_BYTES",
            maximum=2_147_483_647,
        )
        raw_unauthenticated = os.getenv("AMG_ALLOW_UNAUTHENTICATED", "false").strip().lower()
        if raw_unauthenticated not in {"0", "1", "false", "true", "no", "yes", "off", "on"}:
            raise ConfigError("AMG_ALLOW_UNAUTHENTICATED must be a boolean")
        self.allow_unauthenticated = raw_unauthenticated in {"1", "true", "yes", "on"}
        self._validate()

    @staticmethod
    def _resolve_config_path() -> Path:
        raw = Path(os.getenv("AMG_CONFIG", "config/models.yaml"))
        if raw.is_absolute():
            return raw
        cwd_candidate = Path.cwd() / raw
        if cwd_candidate.exists():
            return cwd_candidate
        return PROJECT_ROOT / raw

    @staticmethod
    def _load_yaml(path: Path) -> dict[str, Any]:
        if not path.exists():
            raise ConfigError(f"Config file not found: {path}")
        raw = path.read_bytes()
        max_bytes = _strict_positive_int(
            os.getenv("AMG_CONFIG_MAX_BYTES", str(MAX_CONFIG_BYTES)),
            "AMG_CONFIG_MAX_BYTES",
            maximum=64 * 1024 * 1024,
        )
        if len(raw) > max_bytes:
            raise ConfigError(f"Config file is too large ({len(raw)} > {max_bytes} bytes)")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ConfigError("Config file must be UTF-8") from exc
        try:
            data = yaml.load(text, Loader=UniqueKeyLoader) or {}  # nosec B506
        except yaml.YAMLError as exc:
            raise ConfigError(f"Invalid YAML: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError("Top-level YAML value must be a mapping")
        return data

    def reload(self) -> None:
        data = self._load_yaml(self.path)
        old = self.data
        self.data = data
        try:
            self._validate()
        except Exception:
            self.data = old
            raise

    def _validate(self) -> None:
        for key in ("providers", "models", "profiles", "router"):
            if key not in self.data:
                raise ConfigError(f"Missing top-level config key: {key}")
            if not isinstance(self.data[key], dict):
                raise ConfigError(f"Top-level config key {key!r} must be a mapping")

        for name, cfg in self.providers.items():
            if not SAFE_NAME_RE.fullmatch(str(name)):
                raise ConfigError(f"Provider name {name!r} must match {SAFE_NAME_RE.pattern}")
            if not isinstance(cfg, dict):
                raise ConfigError(f"Provider {name!r} must be a mapping")
            base_url = str(cfg.get("base_url", "")).strip()
            parsed = urlparse(base_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ConfigError(f"Provider {name!r} has invalid base_url: {base_url!r}")
            if parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ConfigError(
                    f"Provider {name!r} base_url must not contain credentials, query parameters, or fragments"
                )
            for timeout_key in (
                "connect_timeout_seconds", "read_timeout_seconds", "write_timeout_seconds", "pool_timeout_seconds"
            ):
                if timeout_key in cfg and _finite_float(cfg[timeout_key], f"Provider {name!r} {timeout_key}") <= 0:
                    raise ConfigError(f"Provider {name!r} {timeout_key} must be > 0")
            for pool_key in ("max_connections", "max_keepalive_connections"):
                if pool_key in cfg:
                    _strict_positive_int(cfg[pool_key], f"Provider {name!r} {pool_key}", maximum=10000)
            max_connections = _strict_positive_int(
                cfg.get("max_connections", 100),
                f"Provider {name!r} max_connections",
                maximum=10000,
            )
            max_keepalive = _strict_positive_int(
                cfg.get("max_keepalive_connections", min(20, max_connections)),
                f"Provider {name!r} max_keepalive_connections",
                maximum=10000,
            )
            if max_keepalive > max_connections:
                raise ConfigError(f"Provider {name!r} max_keepalive_connections cannot exceed max_connections")
            if not isinstance(cfg.get("retry_statuses", []), list):
                raise ConfigError(f"Provider {name!r} retry_statuses must be a list")
            for status in cfg.get("retry_statuses", []):
                try:
                    _strict_positive_int(
                        status,
                        f"Provider {name!r} retry status",
                        minimum=100,
                        maximum=599,
                    )
                except ConfigError as exc:
                    raise ConfigError(
                        f"Provider {name!r} retry status {status!r} must be an HTTP status code"
                    ) from exc
            if not isinstance(cfg.get("fallback_error_codes", []), list):
                raise ConfigError(f"Provider {name!r} fallback_error_codes must be a list")
            api_key_envs = cfg.get("api_key_envs", [])
            if not isinstance(api_key_envs, list) or any(
                not isinstance(env_name, str) or not SAFE_NAME_RE.fullmatch(env_name)
                for env_name in api_key_envs
            ):
                raise ConfigError(f"Provider {name!r} api_key_envs must be a list of environment variable names")
            if len(set(api_key_envs)) != len(api_key_envs):
                raise ConfigError(f"Provider {name!r} api_key_envs must not contain duplicates")
            for mapping_key in ("headers", "env_headers", "query_params"):
                if not isinstance(cfg.get(mapping_key, {}), dict):
                    raise ConfigError(f"Provider {name!r} {mapping_key} must be a mapping")
                for map_key, map_value in cfg.get(mapping_key, {}).items():
                    if any(ch in str(map_key) + str(map_value) for ch in "\r\n"):
                        raise ConfigError(f"Provider {name!r} {mapping_key} contains a newline")
            for numeric_key, default in (
                ("max_concurrency", 16),
                ("queue_timeout_seconds", 30),
                ("max_retries_per_candidate", 1),
                ("circuit_failure_threshold", 5),
                ("circuit_recovery_seconds", 60),
                ("max_retry_after_seconds", 30),
            ):
                value = cfg.get(numeric_key, default)
                minimum = 0 if numeric_key == "max_retries_per_candidate" else 1
                _strict_positive_int(value, f"Provider {name!r} {numeric_key}", minimum=minimum, maximum=100000)
            for bool_key in ("auth_required", "local"):
                if bool_key in cfg and not isinstance(cfg[bool_key], bool):
                    raise ConfigError(f"Provider {name!r} {bool_key} must be a boolean")

        for alias, cfg in self.models.items():
            if not SAFE_NAME_RE.fullmatch(str(alias)) or str(alias) == "auto" or str(alias).startswith("auto-"):
                raise ConfigError(
                    f"Model alias {alias!r} must be a safe identifier and must not use the reserved auto/auto-* namespace"
                )
            if not isinstance(cfg, dict):
                raise ConfigError(f"Model {alias!r} must be a mapping")
            for key in ("provider", "model", "endpoints", "capabilities", "supported_efforts"):
                if key not in cfg:
                    raise ConfigError(f"Model {alias!r} missing {key!r}")
            if cfg["provider"] not in self.providers:
                raise ConfigError(f"Model {alias!r} references unknown provider {cfg['provider']!r}")
            upstream_model = str(cfg.get("model", ""))
            if not upstream_model or len(upstream_model) > 256 or any(ch in upstream_model for ch in "\r\n"):
                raise ConfigError(f"Model {alias!r} has an invalid upstream model identifier")

            endpoints = set(cfg.get("endpoints", []))
            unknown_endpoints = endpoints - VALID_ENDPOINTS
            if not endpoints or unknown_endpoints:
                raise ConfigError(f"Model {alias!r} has invalid endpoints: {sorted(unknown_endpoints)}")

            efforts = set(cfg.get("supported_efforts", []))
            unknown_efforts = efforts - VALID_EFFORTS
            if not efforts or unknown_efforts:
                raise ConfigError(f"Model {alias!r} has invalid efforts: {sorted(unknown_efforts)}")
            if cfg.get("default_effort") not in efforts:
                raise ConfigError(f"Model {alias!r} default_effort is not supported")

            capabilities = cfg.get("capabilities")
            if not isinstance(capabilities, dict):
                raise ConfigError(f"Model {alias!r} capabilities must be a mapping")
            missing_dims = CAPABILITY_DIMENSIONS - set(capabilities)
            if missing_dims:
                raise ConfigError(f"Model {alias!r} missing capability dimensions: {sorted(missing_dims)}")
            for dim in CAPABILITY_DIMENSIONS:
                value = _finite_float(capabilities[dim], f"Model {alias!r} capability {dim!r}")
                if not 0 <= value <= 100:
                    raise ConfigError(f"Model {alias!r} capability {dim!r} must be 0..100")

            context_window = _strict_positive_int(
                cfg.get("context_window", 0), f"Model {alias!r} context_window", maximum=10_000_000
            )
            max_output_tokens = _strict_positive_int(
                cfg.get("max_output_tokens", 0), f"Model {alias!r} max_output_tokens", maximum=10_000_000
            )
            if max_output_tokens > context_window:
                raise ConfigError(f"Model {alias!r} max_output_tokens cannot exceed context_window")
            for bool_key in (
                "selectable", "supports_reasoning", "supports_vision", "supports_files",
                "supports_audio", "supports_tools",
            ):
                if bool_key in cfg and not isinstance(cfg[bool_key], bool):
                    raise ConfigError(f"Model {alias!r} {bool_key} must be a boolean")
            for price_key in ("input_price_per_mtok", "cached_input_price_per_mtok", "output_price_per_mtok"):
                if _finite_float(cfg.get(price_key, 0.0), f"Model {alias!r} {price_key}") < 0:
                    raise ConfigError(f"Model {alias!r} {price_key} cannot be negative")
            if not isinstance(cfg.get("tool_types", []), list):
                raise ConfigError(f"Model {alias!r} tool_types must be a list")
            for tool_type in cfg.get("tool_types", []):
                if not isinstance(tool_type, str) or not tool_type or len(tool_type) > 64 or any(ch in tool_type for ch in "\r\n"):
                    raise ConfigError(f"Model {alias!r} contains an invalid tool type")
            if cfg.get("supports_tools") and not cfg.get("tool_types"):
                raise ConfigError(f"Model {alias!r} supports_tools=true requires non-empty tool_types")
            if not cfg.get("supports_reasoning", False) and efforts != {"none"}:
                raise ConfigError(f"Model {alias!r} without reasoning support must only expose effort 'none'")
            if _finite_float(cfg.get("effort_scaling", 0.0), f"Model {alias!r} effort_scaling") < 0:
                raise ConfigError(f"Model {alias!r} effort_scaling cannot be negative")
            parameter_map = cfg.get("parameter_map", {})
            drop_parameters = cfg.get("drop_parameters", {})
            if not isinstance(parameter_map, dict) or not isinstance(drop_parameters, dict):
                raise ConfigError(f"Model {alias!r} parameter_map/drop_parameters must be mappings")
            for endpoint_name, mapping in parameter_map.items():
                if endpoint_name not in VALID_ENDPOINTS or not isinstance(mapping, dict):
                    raise ConfigError(f"Model {alias!r} has invalid parameter_map for {endpoint_name!r}")
            for endpoint_name, names in drop_parameters.items():
                if endpoint_name not in VALID_ENDPOINTS or not isinstance(names, list):
                    raise ConfigError(f"Model {alias!r} has invalid drop_parameters for {endpoint_name!r}")

        for name, profile in self.profiles.items():
            if not SAFE_NAME_RE.fullmatch(str(name)):
                raise ConfigError(f"Profile name {name!r} must match {SAFE_NAME_RE.pattern}")
            if not isinstance(profile, dict):
                raise ConfigError(f"Profile {name!r} must be a mapping")
            aliases = profile.get("models", [])
            if not isinstance(aliases, list) or not aliases:
                raise ConfigError(f"Profile {name!r} must contain at least one model")
            if not all(isinstance(alias, str) and alias for alias in aliases):
                raise ConfigError(f"Profile {name!r} model aliases must be non-empty strings")
            if len(aliases) != len(set(aliases)):
                raise ConfigError(f"Profile {name!r} contains duplicate model aliases")
            for alias in aliases:
                if alias not in self.models:
                    raise ConfigError(f"Profile {name!r} references unknown model {alias!r}")
                if not self.models[alias].get("selectable", True):
                    raise ConfigError(f"Profile {name!r} references non-selectable model {alias!r}")
            weights = [_finite_float(profile.get(k, 0.0), f"Profile {name!r} {k}") for k in ("quality_weight", "cost_weight", "latency_weight")]
            if any(v < 0 for v in weights) or sum(weights) <= 0:
                raise ConfigError(f"Profile {name!r} has invalid selection weights")
            if "max_estimated_cost_usd" in profile and _finite_float(profile["max_estimated_cost_usd"], f"Profile {name!r} max_estimated_cost_usd") <= 0:
                raise ConfigError(f"Profile {name!r} max_estimated_cost_usd must be > 0")

        default_profile = str(self.router.get("default_profile", ""))
        if default_profile not in self.profiles:
            raise ConfigError(f"Unknown router.default_profile: {default_profile!r}")

        classifier = self.router.get("classifier", {})
        if classifier.get("mode", "rules") not in {"rules", "hybrid"}:
            raise ConfigError("router.classifier.mode must be 'rules' or 'hybrid'")
        if classifier.get("mode", "rules") == "hybrid":
            alias = classifier.get("model")
            if alias not in self.models:
                raise ConfigError(f"Classifier references unknown model {alias!r}")
            if self.models[alias].get("selectable", True):
                raise ConfigError("Classifier model should set selectable: false")
            if "chat_completions" not in self.models[alias].get("endpoints", []):
                raise ConfigError("Classifier model must support chat_completions")
            _strict_positive_int(
                classifier.get("max_input_chars", 12000), "router.classifier.max_input_chars", maximum=1_000_000
            )
            _strict_positive_int(
                classifier.get("max_output_tokens", 800), "router.classifier.max_output_tokens", maximum=1_000_000
            )
            if _finite_float(classifier.get("timeout_seconds", 25), "router.classifier.timeout_seconds") <= 0:
                raise ConfigError("router.classifier.timeout_seconds must be > 0")
            if _strict_positive_int(classifier.get("min_level", 2), "router.classifier.min_level", minimum=0, maximum=5) not in range(6):
                raise ConfigError("router.classifier.min_level must be 0..5")
            confidence_trigger = _finite_float(classifier.get("confidence_trigger", 0.72), "router.classifier.confidence_trigger")
            if not 0 <= confidence_trigger <= 1:
                raise ConfigError("router.classifier.confidence_trigger must be 0..1")
            simple_confidence_floor = _finite_float(classifier.get("simple_confidence_floor", 0.62), "router.classifier.simple_confidence_floor")
            if not 0 <= simple_confidence_floor <= 1:
                raise ConfigError("router.classifier.simple_confidence_floor must be 0..1")
            if simple_confidence_floor > confidence_trigger:
                raise ConfigError("router.classifier.simple_confidence_floor cannot exceed confidence_trigger")
            rule_weight = _finite_float(classifier.get("rule_weight", 0.55), "router.classifier.rule_weight")
            if not 0 <= rule_weight <= 1:
                raise ConfigError("router.classifier.rule_weight must be 0..1")

        for map_name in ("minimum_suitability", "minimum_capability_margin"):
            values = self.router.get(map_name, {})
            if not isinstance(values, dict) or any(str(level) not in values for level in range(6)):
                raise ConfigError(f"router.{map_name} must define levels 0 through 5")
            numeric = [_finite_float(values[str(level)], f"router.{map_name}.{level}") for level in range(6)]
            if map_name == "minimum_suitability" and any(not 0 <= value <= 1.5 for value in numeric):
                raise ConfigError("router.minimum_suitability values must be 0..1.5")
            if map_name == "minimum_capability_margin" and any(not -1 <= value <= 1 for value in numeric):
                raise ConfigError("router.minimum_capability_margin values must be -1..1")
        confirmation = self.router.get("confirmation", {})
        _strict_positive_int(
            confirmation.get("min_level", 4), "router.confirmation.min_level", minimum=0, maximum=5
        )
        _strict_positive_int(
            confirmation.get("confidence_min_level", 2),
            "router.confirmation.confidence_min_level",
            minimum=0,
            maximum=5,
        )
        confidence_below = _finite_float(
            confirmation.get("confidence_below", 0.58), "router.confirmation.confidence_below"
        )
        if not 0 <= confidence_below <= 1:
            raise ConfigError("router.confirmation.confidence_below must be 0..1")
        _strict_positive_int(confirmation.get("expires_seconds", 900), "router.confirmation.expires_seconds")
        _strict_positive_int(
            confirmation.get("stale_claim_seconds", 120), "router.confirmation.stale_claim_seconds"
        )
        for key in (
            "max_upstream_concurrency",
            "max_classifier_concurrency",
            "image_token_reserve",
            "unknown_file_token_reserve",
            "unknown_audio_token_reserve",
            "max_pending_confirmations",
            "max_response_routes",
            "max_persisted_request_bytes",
        ):
            _strict_positive_int(self.runtime.get(key, 1), f"runtime.{key}", maximum=1_000_000_000)
        for key, default in (
            ("upstream_queue_timeout_seconds", 30),
            ("classifier_queue_timeout_seconds", 5),
            ("max_classifier_response_bytes", 1024 * 1024),
            ("max_upstream_response_bytes", 64 * 1024 * 1024),
            ("max_upstream_error_bytes", 1024 * 1024),
            ("max_stream_bytes", 256 * 1024 * 1024),
            ("max_stream_seconds", 3600),
            ("first_sse_event_max_bytes", 256 * 1024),
            ("terminal_confirmation_retention_seconds", 7 * 24 * 3600),
        ):
            _strict_positive_int(self.runtime.get(key, default), f"runtime.{key}", maximum=2_147_483_647)
        _strict_positive_int(
            self.runtime.get("response_route_ttl_seconds", 604800),
            "runtime.response_route_ttl_seconds",
            maximum=2_147_483_647,
        )
        if self.runtime.get("unknown_previous_response_policy", "reject") not in {"reject", "allow"}:
            raise ConfigError("runtime.unknown_previous_response_policy must be reject or allow")
        for bool_key in (
            "expose_route_field",
            "accept_legacy_metadata_route_keys",
            "inject_safety_identifier",
            "require_stream_terminal_event",
        ):
            if bool_key in self.runtime and not isinstance(self.runtime[bool_key], bool):
                raise ConfigError(f"runtime.{bool_key} must be a boolean")
        catalog = str(self.runtime.get("model_catalog_mode", "compact"))
        if catalog not in {"minimal", "full", "compact", "expanded"}:
            raise ConfigError("runtime.model_catalog_mode must be minimal, full, compact, or expanded")
        route_field_name = str(self.runtime.get("route_field_name", "amg_router")).strip()
        if not route_field_name or len(route_field_name) > 64:
            raise ConfigError("runtime.route_field_name must be a non-empty string up to 64 characters")
        if route_field_name in {"id", "object", "model", "choices", "output", "usage", "error"}:
            raise ConfigError("runtime.route_field_name collides with a standard API response field")
        expected_map = self.runtime.get("default_expected_output_tokens_by_level", {})
        if not isinstance(expected_map, dict) or any(str(level) not in expected_map for level in range(6)):
            raise ConfigError("runtime.default_expected_output_tokens_by_level must define levels 0 through 5")
        for level in range(6):
            _strict_positive_int(
                expected_map[str(level)],
                f"runtime.default_expected_output_tokens_by_level.{level}",
                maximum=10_000_000,
            )
        reserve_map = self.runtime.get("reasoning_output_reserve_tokens", {})
        if not isinstance(reserve_map, dict):
            raise ConfigError("runtime.reasoning_output_reserve_tokens must be a mapping")
        for effort in VALID_EFFORTS:
            if effort not in reserve_map:
                raise ConfigError(f"runtime.reasoning_output_reserve_tokens.{effort} must be >= 0")
            _strict_positive_int(
                reserve_map[effort],
                f"runtime.reasoning_output_reserve_tokens.{effort}",
                minimum=0,
                maximum=10_000_000,
            )

    @property
    def models(self) -> dict[str, Any]:
        return self.data["models"]

    @property
    def profiles(self) -> dict[str, Any]:
        return self.data["profiles"]

    @property
    def providers(self) -> dict[str, Any]:
        return self.data["providers"]

    @property
    def router(self) -> dict[str, Any]:
        return self.data["router"]

    @property
    def runtime(self) -> dict[str, Any]:
        return self.data.get("runtime", {})

    def security_warnings(self) -> list[str]:
        warnings: list[str] = []
        named = os.getenv("AMG_API_KEYS", "").strip()
        insecure_values = {"change-me", "dev-test-only", "password", "secret"}
        has_key = bool(named or self.api_key)
        if not has_key:
            if self.allow_unauthenticated:
                warnings.append("Gateway authentication is disabled by AMG_ALLOW_UNAUTHENTICATED=true")
            else:
                warnings.append("No gateway API key is configured; authenticated endpoints will reject requests")
        if self.api_key in insecure_values or any(f"={value}" in named or f'"{value}"' in named for value in insecure_values):
            warnings.append("A gateway API key uses an insecure placeholder value")
        if not self.store_secret:
            warnings.append("AMG_STORE_SECRET is not set; pending-store encryption derives from gateway keys")
        if not os.getenv("AMG_ADMIN_API_KEY", "").strip() and '"role":"admin"' not in named.replace(" ", ""):
            warnings.append("No dedicated administrator key is configured; admin endpoints cannot be safely delegated")
        return warnings


settings = Settings()
