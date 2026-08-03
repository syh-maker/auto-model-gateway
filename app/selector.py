from __future__ import annotations

import math
import os
from typing import Any

from .config import settings
from .schemas import CandidateScore, RouteDecision, TaskAssessment


EFFORT_ORDER = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
EFFORT_BONUS = {
    "none": 0.00,
    "minimal": 0.012,
    "low": 0.028,
    "medium": 0.060,
    "high": 0.100,
    "xhigh": 0.135,
    "max": 0.165,
}
EFFORT_COST = {
    "none": 0.00,
    "minimal": 0.02,
    "low": 0.05,
    "medium": 0.11,
    "high": 0.20,
    "xhigh": 0.31,
    "max": 0.43,
}
EFFORT_EXPECTED_OUTPUT_MULTIPLIER = {
    "none": 1.00,
    "minimal": 1.02,
    "low": 1.06,
    "medium": 1.14,
    "high": 1.28,
    "xhigh": 1.48,
    "max": 1.78,
}
EFFORT_UPPER_OUTPUT_MULTIPLIER = {
    "none": 1.00,
    "minimal": 1.04,
    "low": 1.10,
    "medium": 1.24,
    "high": 1.48,
    "xhigh": 1.78,
    "max": 2.15,
}
class RouteUnavailableError(ValueError):
    """A compatible route exists, but no configured upstream is currently usable."""


DIMENSIONS = [
    "general",
    "reasoning",
    "coding",
    "research",
    "tool_use",
    "agentic",
    "exactness",
    "instruction_following",
]


def parse_model_spec(model: str) -> tuple[str, str | None, str]:
    """Return alias-or-auto, requested effort, and mode.

    Supported examples: auto, auto:quality, auto-quality, auto@high,
    auto:frontier-only@none, auto-frontier-only@none, balanced, balanced@medium.
    """
    model = model.strip()
    if "@" in model:
        alias, effort = model.rsplit("@", 1)
        alias = alias.strip()
        mode = "auto" if alias == "auto" or alias.startswith(("auto:", "auto-")) else "manual"
        return alias, effort.strip(), mode
    if model == "auto" or model.startswith(("auto:", "auto-")):
        return model, None, "auto"
    return model, None, "manual"


def _effective_capability(cfg: dict[str, Any], effort: str) -> dict[str, float]:
    base = {k: float(cfg["capabilities"].get(k, 0)) / 100.0 for k in DIMENSIONS}
    scale = float(cfg.get("effort_scaling", 1.0))
    bonus = EFFORT_BONUS[effort] * scale
    multipliers = {
        "general": 0.22,
        "reasoning": 1.00,
        "coding": 0.52,
        "research": 0.42,
        "tool_use": 0.15,
        "agentic": 0.72,
        "exactness": 0.60,
        "instruction_following": 0.28,
    }
    return {
        k: min(0.995, value + (1.0 - value) * bonus * multipliers[k])
        for k, value in base.items()
    }


def _requirements(assessment: TaskAssessment) -> dict[str, float]:
    scores = assessment.scores
    level_floor = [0.28, 0.38, 0.50, 0.64, 0.76, 0.86][assessment.level]
    req = {k: max(0.12, getattr(scores, k) / 100.0) for k in DIMENSIONS}
    req["general"] = max(req["general"], level_floor)
    req["instruction_following"] = max(req["instruction_following"], level_floor - 0.08)
    if assessment.task_type == "coding":
        req["coding"] = max(req["coding"], level_floor)
    if assessment.task_type == "research":
        req["research"] = max(req["research"], level_floor - 0.04)
    if assessment.requires_tools:
        req["tool_use"] = max(req["tool_use"], 0.68)
    if assessment.level >= 3:
        req["reasoning"] = max(req["reasoning"], level_floor - 0.03)
        req["exactness"] = max(req["exactness"], level_floor - 0.06)
    return req


def _dimension_weights(assessment: TaskAssessment) -> dict[str, float]:
    weights = {
        "general": 1.0,
        "reasoning": 1.1,
        "coding": 0.35,
        "research": 0.30,
        "tool_use": 0.25,
        "agentic": 0.45,
        "exactness": 0.75,
        "instruction_following": 0.70,
    }
    if assessment.task_type == "coding":
        weights["coding"] = 1.45
        weights["agentic"] = 1.0
    if assessment.task_type == "research":
        weights["research"] = 1.35
        weights["reasoning"] = 1.35
    if assessment.requires_tools:
        weights["tool_use"] = 1.45
        weights["agentic"] = max(weights["agentic"], 1.0)
    if assessment.risk >= 50:
        weights["exactness"] = 1.50
        weights["instruction_following"] = 1.35
    return weights


def _required_effort_rank(assessment: TaskAssessment, model_cfg: dict[str, Any]) -> int:
    reasoning = assessment.scores.reasoning
    if reasoning >= 96:
        base_rank = EFFORT_ORDER.index("max")
    elif reasoning >= 83:
        base_rank = EFFORT_ORDER.index("xhigh")
    elif reasoning >= 66:
        base_rank = EFFORT_ORDER.index("high")
    elif reasoning >= 46:
        base_rank = EFFORT_ORDER.index("medium")
    elif reasoning >= 30:
        base_rank = EFFORT_ORDER.index("low")
    else:
        base_rank = EFFORT_ORDER.index("none")

    base_reasoning = float(model_cfg.get("capabilities", {}).get("reasoning", 0))
    discount = 2 if base_reasoning >= 94 else 1 if base_reasoning >= 84 else 0
    return max(0, base_rank - discount)


def _hard_effort_floor(assessment: TaskAssessment) -> int:
    # Only risk creates a hard effort floor. Normal tasks still evaluate high-model/low-effort routes.
    if assessment.risk >= 90:
        return EFFORT_ORDER.index("xhigh")
    if assessment.risk >= 55:
        return EFFORT_ORDER.index("high")
    return 0


def _tool_compatible(cfg: dict[str, Any], assessment: TaskAssessment) -> bool:
    if not assessment.requires_tools:
        return True
    if not cfg.get("supports_tools", False):
        return False
    supported = set(str(x) for x in cfg.get("tool_types", ["*"]))
    if "*" in supported:
        return True
    return set(assessment.requested_tool_types).issubset(supported)


def _output_reserve(assessment: TaskAssessment, effort: str, *, upper: bool) -> int:
    if assessment.output_limit_explicit:
        return assessment.requested_output_tokens
    defaults = settings.runtime.get("default_expected_output_tokens_by_level", {})
    base_output = assessment.requested_output_tokens or int(defaults.get(str(assessment.level), 2000))
    multipliers = EFFORT_UPPER_OUTPUT_MULTIPLIER if upper else EFFORT_EXPECTED_OUTPUT_MULTIPLIER
    reserve = max(1, math.ceil(base_output * multipliers[effort]))
    if upper:
        floors = settings.runtime.get("reasoning_output_reserve_tokens", {})
        reserve = max(reserve, int(floors.get(effort, 0)))
    return reserve


def _pricing_cost(
    cfg: dict[str, Any], assessment: TaskAssessment, effort: str, *, upper: bool = False
) -> float:
    input_price = float(cfg.get("input_price_per_mtok", 0.0))
    output_price = float(cfg.get("output_price_per_mtok", 0.0))
    reserved_output = _output_reserve(assessment, effort, upper=upper)
    # Provider long-context pricing is normally keyed to prompt/input tokens,
    # not the combined prompt + reserved completion capacity. Context-fit checks
    # below still use the combined value.
    if assessment.estimated_input_tokens > int(cfg.get("long_context_threshold", 10**18)):
        input_price *= float(cfg.get("long_context_input_multiplier", 1.0))
        output_price *= float(cfg.get("long_context_output_multiplier", 1.0))
    return (
        assessment.estimated_input_tokens * input_price / 1_000_000
        + reserved_output * output_price / 1_000_000
    )


def _max_reference_price() -> float:
    values = []
    for cfg in settings.models.values():
        if cfg.get("selectable", True):
            values.append(float(cfg.get("input_price_per_mtok", 0.0)) + float(cfg.get("output_price_per_mtok", 0.0)) * 0.35)
    return max(values or [1.0])



def _provider_credential_available(model_cfg: dict[str, Any]) -> bool:
    provider_cfg = settings.providers[model_cfg["provider"]]
    if not provider_cfg.get("auth_required", False):
        return True
    return bool(os.getenv(provider_cfg.get("api_key_env", ""), provider_cfg.get("api_key", "")))


def _candidate(
    alias: str,
    effort: str,
    assessment: TaskAssessment,
    endpoint: str,
    profile_cfg: dict[str, Any],
) -> CandidateScore | None:
    cfg = settings.models[alias]
    if not cfg.get("selectable", True):
        return None
    if not cfg.get("conversation_executable", True):
        return None
    if profile_cfg.get("_require_available_provider") and not _provider_credential_available(cfg):
        return None
    if endpoint not in cfg.get("endpoints", []):
        return None
    if effort not in cfg.get("supported_efforts", []):
        return None
    if EFFORT_ORDER.index(effort) < _hard_effort_floor(assessment):
        return None
    requested_modality = assessment.output_modality
    if requested_modality not in set(cfg.get("output_modalities", ["text"])):
        return None
    if assessment.needs_vision and not cfg.get("supports_vision", False):
        return None
    if assessment.needs_files and not cfg.get("supports_files", False):
        return None
    if assessment.needs_audio and not cfg.get("supports_audio", False):
        return None
    if not _tool_compatible(cfg, assessment):
        return None
    media_output = assessment.output_modality != "text"
    reserved_output = 1 if media_output else _output_reserve(assessment, effort, upper=True)
    if not media_output and reserved_output > int(cfg.get("max_output_tokens", 0)):
        return None
    input_tokens_for_fit = assessment.routing_input_tokens if media_output else assessment.estimated_input_tokens
    candidate_context = input_tokens_for_fit + reserved_output
    if candidate_context > int(cfg.get("context_window", 0)):
        return None

    req = _requirements(assessment)
    caps = _effective_capability(cfg, effort)
    weights = _dimension_weights(assessment)
    total_weight = sum(weights.values())

    ratios = {k: caps[k] / max(req[k], 0.05) for k in DIMENSIONS}
    weighted_ratio = sum(weights[k] * min(ratios[k], 1.12) for k in DIMENSIONS) / total_weight
    deficits = {k: max(0.0, req[k] - caps[k]) for k in DIMENSIONS}
    deficit_penalty = sum(weights[k] * deficits[k] ** 2 for k in DIMENSIONS) / total_weight
    critical = [k for k in DIMENSIONS if req[k] >= 0.58 and weights[k] >= 0.70]
    margin = min((caps[k] - req[k] for k in critical), default=min(caps[k] - req[k] for k in DIMENSIONS))

    required_rank = _required_effort_rank(assessment, cfg)
    effort_gap = max(0, required_rank - EFFORT_ORDER.index(effort))
    effort_adequacy = max(0.0, 1.0 - effort_gap * 0.20)
    effort_penalty = effort_gap * 0.026

    suitability = max(
        0.0,
        min(1.5, weighted_ratio - 1.55 * deficit_penalty + min(0.05, margin * 0.10) - effort_penalty),
    )
    quality = sum(weights[k] * caps[k] for k in DIMENSIONS) / total_weight

    estimated_cost = _pricing_cost(cfg, assessment, effort, upper=False)
    estimated_cost_upper = _pricing_cost(cfg, assessment, effort, upper=True)
    reference_price = _max_reference_price()
    static_price = float(cfg.get("input_price_per_mtok", 0.0)) + float(cfg.get("output_price_per_mtok", 0.0)) * 0.35
    cost = min(1.0, static_price / max(reference_price, 0.001) * 0.72 + EFFORT_COST[effort] * 0.28)
    latency = min(1.0, (float(cfg.get("latency_rank", 5)) - 1.0) / 9.0 + EFFORT_COST[effort] * 0.55)
    quality_weight = float(profile_cfg.get("quality_weight", 0.72))
    cost_weight = float(profile_cfg.get("cost_weight", 0.20))
    latency_weight = float(profile_cfg.get("latency_weight", 0.08))
    utility = (
        suitability * 0.38
        + quality * quality_weight
        + effort_adequacy * 0.05
        - cost * cost_weight * 2.40
        - latency * latency_weight * 1.45
    )

    context_utilization = candidate_context / max(1, int(cfg.get("context_window", 1)))
    reasons = [
        f"能力适配度 {suitability:.3f}",
        f"质量先验 {quality:.3f}",
        f"关键能力余量 {margin:+.3f}",
        f"推理等级充分度 {effort_adequacy:.2f}",
        f"估算费用 ${estimated_cost:.4f}（保守上界 ${estimated_cost_upper:.4f}）",
    ]
    return CandidateScore(
        model_alias=alias,
        provider=cfg["provider"],
        upstream_model=cfg["model"],
        reasoning_effort=effort,
        suitability=round(suitability, 4),
        quality_score=round(quality, 4),
        utility_score=round(utility, 4),
        cost_score=round(cost, 4),
        latency_score=round(latency, 4),
        capability_margin=round(margin, 4),
        effort_adequacy=round(effort_adequacy, 4),
        estimated_cost_usd=round(estimated_cost, 6),
        estimated_cost_upper_usd=round(estimated_cost_upper, 6),
        reserved_output_tokens=reserved_output,
        context_utilization=round(context_utilization, 5),
        endpoint=endpoint,
        reasons=reasons,
    )


def _profile_for(model: str, options: dict[str, Any]) -> tuple[str, dict[str, Any], list[str]]:
    if model.startswith("auto:"):
        profile_name = model.split(":", 1)[1]
    elif model.startswith("auto-"):
        profile_name = model.split("-", 1)[1]
    else:
        profile_name = str(options.get("profile") or settings.router.get("default_profile", "balanced"))
    if profile_name not in settings.profiles:
        raise ValueError(f"Unknown auto profile: {profile_name}")
    profile = dict(settings.profiles[profile_name])
    allowed = list(profile.get("models", []))
    requested = options.get("allowed_models")
    if requested is not None:
        if not isinstance(requested, list) or not all(isinstance(x, str) for x in requested):
            raise ValueError("allowed_models must be a list of model aliases")
        requested_set = set(requested)
        unknown = requested_set - set(settings.models)
        if unknown:
            raise ValueError(f"allowed_models contains unknown aliases: {sorted(unknown)}")
        allowed = [m for m in allowed if m in requested_set]
    if not allowed:
        raise ValueError("No model remains in the selected auto range")
    return profile_name, profile, allowed


def select_route(
    model: str,
    assessment: TaskAssessment,
    endpoint: str,
    metadata: dict[str, Any] | None = None,
) -> RouteDecision:
    options = metadata or {}
    alias_or_auto, requested_effort, mode = parse_model_spec(model)
    candidates: list[CandidateScore] = []
    profile_name = "manual"
    budget: float | None = None
    if options.get("max_estimated_cost_usd") is not None:
        if isinstance(options["max_estimated_cost_usd"], bool):
            raise ValueError("max_estimated_cost_usd must be a finite number > 0")
        try:
            budget = float(options["max_estimated_cost_usd"])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("max_estimated_cost_usd must be a finite number") from exc
        if not math.isfinite(budget) or budget <= 0:
            raise ValueError("max_estimated_cost_usd must be a finite number > 0")

    if mode == "auto":
        profile_name, profile_cfg, aliases = _profile_for(alias_or_auto, options)
        # Keep the default automatic profile economical: easy tasks should not
        # jump to balanced/frontier models merely because one vendor happens to
        # offer a strong model cheaply. Explicit profiles (quality/frontier-only)
        # still retain their requested range when no matching lower tier exists.
        tiers_by_level = {
            0: {"economy"},
            1: {"economy"},
            2: {"economy", "balanced"},
            3: {"balanced", "frontier"},
            4: {"frontier"},
            5: {"frontier"},
        }
        level_scoped = [
            alias for alias in aliases
            if settings.models[alias].get("routing_tier") in tiers_by_level[assessment.level]
        ]
        if level_scoped:
            aliases = level_scoped
        if budget is None and profile_cfg.get("max_estimated_cost_usd") is not None:
            if isinstance(profile_cfg["max_estimated_cost_usd"], bool):
                raise ValueError("max_estimated_cost_usd must be a finite number > 0")
            budget = float(profile_cfg["max_estimated_cost_usd"])
            if not math.isfinite(budget) or budget <= 0:
                raise ValueError("max_estimated_cost_usd must be a finite number > 0")

        fixed_auto_effort = requested_effort or options.get("reasoning_effort")
        if fixed_auto_effort is not None:
            fixed_auto_effort = str(fixed_auto_effort)
            if fixed_auto_effort not in EFFORT_ORDER:
                raise ValueError(f"Unknown reasoning effort: {fixed_auto_effort!r}")

        if options.get("_require_available_provider"):
            profile_cfg["_require_available_provider"] = True
        for alias in aliases:
            model_cfg = settings.models[alias]
            for effort in model_cfg.get("supported_efforts", []):
                if fixed_auto_effort is not None and effort != fixed_auto_effort:
                    continue
                item = _candidate(alias, effort, assessment, endpoint, profile_cfg)
                if item:
                    candidates.append(item)
        if not candidates:
            if profile_cfg.get("_require_available_provider"):
                compatibility_profile = dict(profile_cfg)
                compatibility_profile.pop("_require_available_provider", None)
                compatible_without_credentials = any(
                    _candidate(alias, effort, assessment, endpoint, compatibility_profile)
                    for alias in aliases
                    for effort in settings.models[alias].get("supported_efforts", [])
                    if fixed_auto_effort is None or effort == fixed_auto_effort
                )
                if compatible_without_credentials:
                    raise RouteUnavailableError(
                        "Compatible models exist, but their provider credentials are not configured"
                    )
            raise ValueError(
                "No model in the selected range supports this request's endpoint, context/output size, files, vision, audio, tools, or mandatory risk effort floor"
            )

        min_suitability = float(settings.router.get("minimum_suitability", {}).get(str(assessment.level), 0.80))
        margin_floor = float(settings.router.get("minimum_capability_margin", {}).get(str(assessment.level), -0.10))
        suitable = [
            c for c in candidates
            if c.suitability >= min_suitability and c.capability_margin >= margin_floor
        ]
        budget_suitable = [c for c in suitable if budget is None or c.estimated_cost_upper_usd <= budget]
        pool = budget_suitable or suitable or candidates
        pool.sort(
            key=lambda c: (c.utility_score, c.suitability, c.quality_score, -c.estimated_cost_usd),
            reverse=True,
        )
        selected = pool[0]
        selection_mode = f"auto:{profile_name}"
        if fixed_auto_effort is not None:
            selection_mode += f"@{fixed_auto_effort}"
    else:
        alias = alias_or_auto
        if alias not in settings.models or not settings.models[alias].get("selectable", True):
            raise ValueError(f"Unknown or non-selectable model alias: {alias}")
        cfg = settings.models[alias]
        effort = requested_effort or str(options.get("reasoning_effort") or cfg.get("default_effort", "medium"))
        if effort not in cfg.get("supported_efforts", []):
            supported = ", ".join(cfg.get("supported_efforts", []))
            raise ValueError(f"Model {alias!r} does not support effort {effort!r}; supported: {supported}")
        if options.get("_require_available_provider") and not _provider_credential_available(cfg):
            raise RouteUnavailableError(
                f"Provider credential is not configured for model alias {alias!r}"
            )
        manual_profile = {
            "quality_weight": 1.0,
            "cost_weight": 0.0,
            "latency_weight": 0.0,
            "_require_available_provider": bool(options.get("_require_available_provider")),
        }
        selected = _candidate(alias, effort, assessment, endpoint, manual_profile)
        if not selected:
            raise ValueError(
                f"Model {alias!r} is incompatible with endpoint/context/output/files/vision/audio/tools or the mandatory risk effort floor"
            )
        candidates = [selected]
        selection_mode = "manual-fixed"

    ranked = sorted(
        candidates,
        key=lambda c: (c.utility_score, c.suitability, c.quality_score, -c.estimated_cost_usd),
        reverse=True,
    )
    diagnostic_candidates = [selected] + [
        c for c in ranked
        if (c.model_alias, c.reasoning_effort) != (selected.model_alias, selected.reasoning_effort)
    ]

    confirmation_reasons: list[str] = []
    confirm_cfg = settings.router.get("confirmation", {})
    if assessment.level >= int(confirm_cfg.get("min_level", 4)):
        confirmation_reasons.append(f"任务等级 L{assessment.level} 达到确认门槛")
    confidence_min_level = int(confirm_cfg.get("confidence_min_level", 2))
    if assessment.level >= confidence_min_level and assessment.confidence < float(confirm_cfg.get("confidence_below", 0.58)):
        confirmation_reasons.append(f"分类置信度较低：{assessment.confidence:.2f}")

    min_suitability = float(settings.router.get("minimum_suitability", {}).get(str(assessment.level), 0.80))
    margin_floor = float(settings.router.get("minimum_capability_margin", {}).get(str(assessment.level), -0.10))
    if selected.suitability < min_suitability or selected.capability_margin < margin_floor:
        confirmation_reasons.append(
            f"最佳候选未达到 L{assessment.level} 安全门槛：适配度 {selected.suitability:.2f}/{min_suitability:.2f}，"
            f"能力余量 {selected.capability_margin:+.2f}/{margin_floor:+.2f}"
        )
    if budget is not None and selected.estimated_cost_upper_usd > budget:
        confirmation_reasons.append(
            f"没有安全候选满足单次预算 ${budget:.4f}；推荐方案保守上界 ${selected.estimated_cost_upper_usd:.4f}"
        )
    if mode == "manual" and bool(confirm_cfg.get("manual_underpowered", True)):
        if (
            selected.suitability < min_suitability
            or selected.capability_margin < margin_floor
            or selected.effort_adequacy < 0.60
        ):
            confirmation_reasons.append("手动固定的模型/推理等级可能不足以完成当前任务")

    fallback_pool = [
        c for c in ranked
        if (c.model_alias, c.reasoning_effort) != (selected.model_alias, selected.reasoning_effort)
        and c.suitability >= min_suitability
        and c.capability_margin >= margin_floor
        and c.suitability >= max(0.0, selected.suitability - 0.04)
    ]
    # Fail over by the same utility policy used for primary selection. Prefer one
    # safe route per different upstream model before retrying another effort on
    # the failed model, and prevent a small request from silently jumping to an
    # excessively expensive route.
    cost_ceiling = max(selected.estimated_cost_upper_usd * 6.0, selected.estimated_cost_upper_usd + 0.50)
    if assessment.level >= 4:
        cost_ceiling = float("inf")
    different_models: list[CandidateScore] = []
    same_model: list[CandidateScore] = []
    seen_upstream: set[tuple[str, str]] = set()
    for candidate in fallback_pool:
        if candidate.estimated_cost_upper_usd > cost_ceiling:
            continue
        upstream_key = (candidate.provider, candidate.upstream_model)
        if upstream_key != (selected.provider, selected.upstream_model):
            if upstream_key in seen_upstream:
                continue
            seen_upstream.add(upstream_key)
            different_models.append(candidate)
        else:
            same_model.append(candidate)
    fallback = (different_models + same_model)[:4]

    return RouteDecision(
        level=assessment.level,
        score=assessment.complexity_score,
        task_type=assessment.task_type,
        model_alias=selected.model_alias,
        provider=selected.provider,
        upstream_model=selected.upstream_model,
        reasoning_effort=selected.reasoning_effort,
        requires_confirmation=bool(confirmation_reasons),
        confirmation_reasons=confirmation_reasons,
        confidence=assessment.confidence,
        selection_mode=selection_mode,
        classifier_model=assessment.classifier_model,
        assessment=assessment,
        candidate_scores=diagnostic_candidates[:12],
        fallback_candidates=fallback,
        reasons=[
            f"联合比较模型能力、推理等级、上下文、工具兼容和估算成本后选择 {selected.model_alias}@{selected.reasoning_effort}",
            *selected.reasons,
        ],
    )
