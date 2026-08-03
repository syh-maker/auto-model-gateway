from __future__ import annotations

from typing import Any

from .llm_classifier import classify_with_llm, merge_assessments, should_call
from .schemas import RouteDecision
from .config import settings
from .selector import parse_model_spec, select_route
from .task_analysis import analyze_rules, extract_request_context


def _local_only_selection(model: str, options: dict[str, Any]) -> bool:
    alias_or_auto, _, mode = parse_model_spec(model)
    if mode == "manual":
        cfg = settings.models.get(alias_or_auto)
        return bool(cfg and settings.providers[cfg["provider"]].get("local", False))

    if alias_or_auto.startswith("auto:"):
        profile_name = alias_or_auto.split(":", 1)[1]
    elif alias_or_auto.startswith("auto-"):
        profile_name = alias_or_auto.split("-", 1)[1]
    else:
        profile_name = str(options.get("profile") or settings.router.get("default_profile", "balanced"))
    profile = settings.profiles.get(profile_name, {})
    aliases = [alias for alias in profile.get("models", []) if alias in settings.models]
    requested = options.get("allowed_models")
    if isinstance(requested, list):
        aliases = [alias for alias in aliases if alias in requested]
    return bool(aliases) and all(
        settings.providers[settings.models[alias]["provider"]].get("local", False)
        for alias in aliases
    )


def _classifier_enabled(model: str, options: dict[str, Any], rule: Any) -> bool:
    mode = options.get("classifier_mode", "auto")
    if mode not in {"auto", "off", "always"}:
        raise ValueError("classifier_mode must be auto, off, or always")
    if mode == "off":
        return False
    if mode == "always":
        return True
    # A local-only route must not silently send its prompt to a cloud classifier.
    if _local_only_selection(model, options):
        return False
    return should_call(rule)


async def resolve_route(
    model: str,
    payload: dict[str, Any],
    api: str,
    metadata: dict[str, Any] | None,
    prior_state: dict[str, Any] | None = None,
) -> RouteDecision:
    ctx = extract_request_context(payload, api)
    rule = analyze_rules(ctx)
    llm = await classify_with_llm(ctx, rule) if _classifier_enabled(model, metadata or {}, rule) else None
    assessment = merge_assessments(rule, llm)
    if prior_state:
        prior_tokens = max(0, int(prior_state.get("chain_tokens", 0)))
        if prior_tokens:
            assessment = assessment.model_copy(deep=True)
            assessment.estimated_input_tokens += prior_tokens
            assessment.total_context_tokens = (
                assessment.estimated_input_tokens + assessment.requested_output_tokens
            )
            assessment.reasons.append(
                f"previous_response_id 路线续接，保守计入约 {prior_tokens} 个历史 tokens"
            )
    endpoint = "chat_completions" if api == "chat" else "responses"
    return select_route(model, assessment, endpoint, metadata)
