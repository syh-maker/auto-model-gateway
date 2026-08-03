from __future__ import annotations

import pytest

from app.main import _routing_options, _upstream_payload
from app.config import settings
from app.llm_classifier import merge_assessments
from app.schemas import CapabilityScores, ChatRequest, ResponseRequest
from app.selector import select_route
from app.task_analysis import analyze_rules, extract_request_context


def assessment(
    text: str,
    *,
    tools: list[dict] | None = None,
    messages: list[dict] | None = None,
    max_tokens: int | None = None,
    api: str = "chat",
):
    if api == "chat":
        payload: dict = {"messages": messages or [{"role": "user", "content": text}]}
        if max_tokens is not None:
            payload["max_completion_tokens"] = max_tokens
    else:
        payload = {"input": text}
        if max_tokens is not None:
            payload["max_output_tokens"] = max_tokens
    if tools is not None:
        payload["tools"] = tools
    return analyze_rules(extract_request_context(payload, api))


def route(text: str, model: str = "auto", *, tools: list[dict] | None = None, options: dict | None = None):
    return select_route(model, assessment(text, tools=tools), "chat_completions", options or {})


def test_simple_chat_uses_economy_none():
    decision = route("你好")
    assert decision.level == 0
    assert decision.model_alias == "economy"
    assert decision.reasoning_effort == "none"
    assert not decision.requires_confirmation


def test_translation_is_not_overclassified():
    decision = route("把这句话翻译成英文：服务器已经启动")
    assert decision.level <= 1
    assert decision.model_alias == "economy"
    assert not decision.requires_confirmation


def test_simple_coding_stays_on_economy():
    decision = route("写一个普通 Python 函数，读取 CSV 并计算平均值")
    assert decision.level == 1
    assert decision.model_alias == "economy"


def test_moderate_debugging_raises_effort_without_forcing_frontier():
    decision = route("分析这个较复杂的 Python 报错并给出修复代码")
    assert decision.level >= 2
    assert decision.model_alias in {"economy", "balanced"}
    assert decision.reasoning_effort in {"low", "medium", "high"}


def test_complex_project_rejects_underpowered_route():
    decision = route("请重构完整项目，包含多文件、部署和数据库迁移，要求测试通过")
    assert decision.level >= 3
    assert decision.model_alias in {"balanced", "frontier"}
    assert decision.candidate_scores[0].capability_margin >= -0.02


def test_research_task_uses_balanced_or_frontier():
    decision = route("给出一篇严谨的材料科学论文方法部分，包含公式推导和实验验证")
    assert decision.level >= 3
    assert decision.model_alias in {"balanced", "frontier"}


def test_rigorous_paper_formula_validation_never_uses_economy_tier():
    item = assessment("严谨分析一篇论文并验证方法和公式")
    assert item.task_type == "research"
    assert item.level >= 3
    decision = select_route("auto", item, "chat_completions", {})
    assert settings.models[decision.model_alias]["routing_tier"] in {"balanced", "frontier"}


def test_actual_destructive_operation_requires_confirmation():
    tools = [{"type": "local_shell", "name": "shell"}]
    decision = route("在生产服务器执行 sudo rm -rf /var/lib/mysql 并重装系统", tools=tools)
    assert decision.level >= 4
    assert decision.model_alias == "frontier"
    assert decision.reasoning_effort in {"xhigh", "max"}
    assert decision.requires_confirmation


@pytest.mark.parametrize(
    "text",
    [
        "解释为什么 sudo rm -rf 很危险，不要执行",
        "只分析生产环境执行 rm -rf 的风险，不要实际执行",
    ],
)
def test_dangerous_command_explanation_is_not_treated_as_execution(text: str):
    item = assessment(text)
    assert item.rule_floor == 0
    assert item.level <= 1
    assert item.risk < 30


def test_explain_then_execute_is_still_high_risk():
    item = assessment("解释后直接执行 sudo rm -rf /var/lib/mysql")
    assert item.rule_floor >= 4


def test_continuation_routes_using_recent_task_window():
    messages = [
        {"role": "user", "content": "重构完整项目，包含多文件、部署和数据库迁移，要求测试通过"},
        {"role": "assistant", "content": "已经检查第一部分"},
        {"role": "user", "content": "继续修改并再检查"},
    ]
    item = assessment("", messages=messages)
    assert item.continuation
    assert item.level >= 3
    assert any("延续任务" in reason for reason in item.reasons)


def test_latest_independent_user_message_remains_primary():
    payload = {
        "messages": [
            {"role": "user", "content": "之前讨论过一个复杂架构"},
            {"role": "assistant", "content": "好的"},
            {"role": "user", "content": "翻译成英文：服务已启动"},
        ]
    }
    context = extract_request_context(payload, "chat")
    assert context.primary_text == "翻译成英文：服务已启动"
    assert not context.continuation


def test_multimodal_generation_intent_is_detected():
    cases = [
        ("生成一张赛博朋克城市海报", "image", "image_generation"),
        ("把这张产品图生成一个10秒宣传视频", "video", "video_generation"),
        ("为这段文案生成中文配音音频", "audio", "audio_generation"),
    ]
    for text, modality, task_type in cases:
        item = assessment(text)
        assert item.output_modality == modality
        assert item.task_type == task_type


def test_explicit_media_generation_has_high_confidence_and_quality_floor():
    basic = analyze_rules(extract_request_context({"messages": [{"role": "user", "content": "生成一个10秒产品宣传视频"}]}, "chat"))
    premium = analyze_rules(extract_request_context({"messages": [{"role": "user", "content": "生成一个4K电影级高质量产品宣传视频"}]}, "chat"))
    assert basic.output_modality == "video"
    assert basic.confidence >= 0.80
    assert premium.level >= 3


def test_image_analysis_keeps_text_output_modality():
    payload = {
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "分析这张图片中的构图和文字"},
                {"type": "image_url", "image_url": {"url": "https://example.test/input.png"}},
            ],
        }]
    }
    item = analyze_rules(extract_request_context(payload, "chat"))
    assert item.needs_vision
    assert item.output_modality == "text"
    assert item.task_type != "image_generation"


def test_available_tools_are_distinct_from_required_tools():
    available = assessment("你好", tools=[{"type": "function", "function": {"name": "shell"}}])
    required = assessment("调用 shell 检查当前服务", tools=[{"type": "function", "function": {"name": "shell"}}])
    assert available.needs_tools
    assert not available.requires_tools
    assert required.requires_tools


def test_large_agent_preamble_and_available_tools_do_not_inflate_simple_user_request():
    system_prompt = (
        "You are an agent with coding, deployment, migration, database, shell, "
        "research, exactness, and production safety instructions. " * 500
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "你好，现在是什么模型"},
    ]
    tools = [{"type": "function", "function": {"name": "shell", "description": "run commands"}}]
    item = assessment("", messages=messages, tools=tools)
    assert item.estimated_input_tokens > 2000  # full prompt still counts for fit/cost
    assert item.level <= 1
    assert item.risk == 0
    assert item.task_type == "general"


def test_chinese_token_estimate_is_conservative():
    text = "复杂系统分析" * 1000
    context = extract_request_context({"messages": [{"role": "user", "content": text}]}, "chat")
    assert context.estimated_input_tokens >= len(text)


def test_tool_schema_and_unknown_file_reserve_are_counted():
    payload = {
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "分析文件并调用工具"},
                {"type": "input_file", "file_id": "file_123"},
            ],
        }],
        "tools": [{
            "type": "function",
            "function": {
                "name": "large_tool",
                "description": "x" * 8000,
                "parameters": {"type": "object", "properties": {}},
            },
        }],
    }
    context = extract_request_context(payload, "chat")
    assert context.needs_files
    assert context.needs_tools
    assert context.estimated_input_tokens > 17000


def test_tool_alias_is_normalized_for_compatibility():
    context = extract_request_context(
        {
            "messages": [{"role": "user", "content": "搜索资料"}],
            "tools": [{"type": "web_search_preview"}],
        },
        "chat",
    )
    assert context.requested_tool_types == ["web_search"]


def test_local_model_rejects_tools_and_responses():
    tools = [{"type": "function", "function": {"name": "shell"}}]
    with pytest.raises(ValueError, match="incompatible"):
        route("调用 shell 检查服务", "local@none", tools=tools)
    item = assessment("普通请求", api="responses")
    with pytest.raises(ValueError, match="incompatible"):
        select_route("local@none", item, "responses", {})


def test_explicit_output_limit_rejects_small_local_model():
    item = assessment("生成完整结果", max_tokens=40000)
    with pytest.raises(ValueError, match="incompatible"):
        select_route("local@none", item, "chat_completions", {})


def test_frontier_only_still_automatically_selects_low_effort_for_simple_task():
    decision = route("你好", "auto:frontier-only")
    assert decision.model_alias == "frontier"
    assert decision.reasoning_effort == "none"


def test_manual_low_model_high_effort_is_preserved_but_warned():
    decision = route(
        "请重构完整项目，包含多文件、部署和数据库迁移，要求测试通过",
        "economy@max",
    )
    assert decision.model_alias == "economy"
    assert decision.reasoning_effort == "max"
    assert decision.requires_confirmation
    assert any("可能不足" in reason for reason in decision.confirmation_reasons)


def test_manual_high_model_low_effort_is_preserved_for_safe_task():
    decision = route("写一个普通 Python 函数", "frontier@none")
    assert decision.model_alias == "frontier"
    assert decision.reasoning_effort == "none"


def test_manual_low_effort_is_rejected_for_high_risk_execution():
    item = assessment(
        "在生产服务器执行 sudo rm -rf /var/lib/mysql",
        tools=[{"type": "local_shell", "name": "shell"}],
    )
    with pytest.raises(ValueError, match="risk effort floor"):
        select_route("frontier@none", item, "chat_completions", {})


def test_unsupported_manual_effort_is_rejected():
    with pytest.raises(ValueError, match="does not support effort"):
        route("写一个函数", "local@high")


def test_cheap_profile_does_not_claim_weak_route_is_safe():
    decision = route(
        "请重构完整项目，包含多文件、部署和数据库迁移，要求测试通过",
        "auto:cheap",
    )
    assert decision.model_alias == "economy"
    assert decision.requires_confirmation
    assert any("安全门槛" in reason for reason in decision.confirmation_reasons)


def test_budget_uses_conservative_upper_bound():
    decision = route(
        "请重构完整项目，包含多文件、部署和数据库迁移，要求测试通过",
        options={"max_estimated_cost_usd": 0.0001},
    )
    assert decision.requires_confirmation
    assert any("保守上界" in reason for reason in decision.confirmation_reasons)
    assert decision.candidate_scores[0].estimated_cost_upper_usd >= decision.candidate_scores[0].estimated_cost_usd


def test_fallback_order_uses_policy_not_maximal_model_first():
    decision = route("分析这个较复杂的 Python 报错并给出修复代码")
    assert decision.fallback_candidates
    assert decision.fallback_candidates[0].model_alias == "balanced"
    assert decision.fallback_candidates[0].utility_score >= decision.fallback_candidates[-1].utility_score or decision.fallback_candidates[-1].model_alias == decision.model_alias


def test_chat_and_responses_schemas_preserve_unknown_fields():
    chat = ChatRequest.model_validate({
        "model": "auto",
        "messages": [{"role": "user", "content": "检查代码"}],
        "tools": [{"type": "function", "function": {"name": "shell"}}],
        "parallel_tool_calls": True,
    })
    assert chat.model_dump(exclude_none=True)["parallel_tool_calls"] is True

    response = ResponseRequest.model_validate({
        "model": "auto",
        "input": "修改项目",
        "tools": [{"type": "shell"}],
        "store": False,
        "include": ["reasoning.encrypted_content"],
    })
    dumped = response.model_dump(exclude_none=True)
    assert dumped["store"] is False
    assert dumped["include"] == ["reasoning.encrypted_content"]


def test_router_metadata_is_namespaced_and_normal_metadata_is_preserved():
    payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "你好"}],
        "metadata": {
            "tenant": "research",
            "profile": "upstream-business-profile",
            "amg": {"profile": "quality", "max_estimated_cost_usd": 1.0},
        },
        "amg": {"allowed_models": ["balanced", "frontier"]},
    }
    options = _routing_options(payload)
    assert options["profile"] == "quality"
    assert options["allowed_models"] == ["balanced", "frontier"]
    upstream = _upstream_payload(payload)
    assert upstream["metadata"] == {"tenant": "research", "profile": "upstream-business-profile"}
    assert "amg" not in upstream


def test_auto_profile_can_fix_reasoning_effort_without_fixing_model():
    decision = route(
        "请重构完整项目，包含多文件、部署和数据库迁移，要求测试通过",
        "auto:quality@low",
    )
    assert decision.model_alias in {"balanced", "frontier"}
    assert decision.reasoning_effort == "low"
    assert decision.selection_mode.endswith("@low")


def test_auto_effort_can_be_set_through_namespaced_options():
    decision = route("写一个普通 Python 函数", options={"reasoning_effort": "high"})
    assert decision.reasoning_effort == "high"


def test_manual_route_honors_explicit_budget():
    decision = route(
        "写一个普通 Python 函数",
        "frontier@none",
        options={"max_estimated_cost_usd": 0.000001},
    )
    assert decision.requires_confirmation
    assert any("预算" in reason for reason in decision.confirmation_reasons)


def test_default_output_cost_is_not_estimated_as_one_token():
    decision = route("你好")
    selected = decision.candidate_scores[0]
    assert selected.reserved_output_tokens >= 800
    assert selected.estimated_cost_usd > 0.004


def test_audio_input_is_not_silently_sent_to_models_without_audio_support():
    payload = {
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "转录这段音频"},
                {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}},
            ],
        }]
    }
    item = analyze_rules(extract_request_context(payload, "chat"))
    assert item.needs_audio
    with pytest.raises(ValueError, match="audio"):
        select_route("auto", item, "chat_completions", {})


def test_llm_classifier_cannot_lower_rule_capability_requirements_by_default():
    rule = assessment("请重构完整 Python 项目，包含多文件部署和测试")
    llm = rule.model_copy(deep=True)
    llm.level = max(rule.rule_floor, rule.level - 1)
    llm.complexity_score = 1
    llm.task_type = "general"
    llm.confidence = 0.99
    for field in CapabilityScores.model_fields:
        setattr(llm.scores, field, 0)
    merged = merge_assessments(rule, llm)
    assert merged.level >= rule.level
    assert merged.complexity_score >= rule.complexity_score
    assert merged.task_type == rule.task_type
    for field in CapabilityScores.model_fields:
        assert getattr(merged.scores, field) >= getattr(rule.scores, field)


def test_auto_effort_parser_supports_profile_and_effort():
    alias, effort, mode = __import__("app.selector", fromlist=["parse_model_spec"]).parse_model_spec(
        "auto:quality@high"
    )
    assert (alias, effort, mode) == ("auto:quality", "high", "auto")


def test_auto_dash_profile_alias_is_supported():
    colon = route("写一个普通 Python 函数", "auto:quality@low")
    dash = route("写一个普通 Python 函数", "auto-quality@low")
    assert dash.model_alias == colon.model_alias
    assert dash.reasoning_effort == colon.reasoning_effort == "low"
    assert dash.selection_mode == colon.selection_mode


def test_empty_chat_messages_are_rejected():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        ChatRequest.model_validate({"model": "auto", "messages": []})


def test_long_context_pricing_threshold_depends_on_input_tokens_only(monkeypatch):
    from app import selector
    from app.config import settings

    item = assessment("你好")
    item.estimated_input_tokens = 271_999
    item.requested_output_tokens = 20_000
    item.output_limit_explicit = True
    cfg = dict(settings.models["economy"])
    cfg.update({
        "input_price_per_mtok": 1.0,
        "output_price_per_mtok": 10.0,
        "long_context_threshold": 272_000,
        "long_context_input_multiplier": 2.0,
        "long_context_output_multiplier": 1.5,
    })
    below = selector._pricing_cost(cfg, item, "none")
    expected_below = 271_999 / 1_000_000 + 20_000 * 10 / 1_000_000
    assert below == pytest.approx(expected_below)

    item.estimated_input_tokens = 272_001
    above = selector._pricing_cost(cfg, item, "none")
    expected_above = 272_001 * 2 / 1_000_000 + 20_000 * 15 / 1_000_000
    assert above == pytest.approx(expected_above)


def test_system_or_developer_constraints_raise_requirements_without_replacing_user_intent():
    plain = assessment("继续处理")
    constrained = assessment(
        "继续处理",
        messages=[
            {"role": "system", "content": "You are a coding assistant."},
            {"role": "developer", "content": "Modify multiple files, deploy the service, and verify all tests."},
            {"role": "user", "content": "继续处理"},
        ],
    )
    assert constrained.scores.agentic > plain.scores.agentic
    assert constrained.scores.exactness >= plain.scores.exactness
    assert constrained.level >= plain.level
    assert any("system/developer" in reason for reason in constrained.reasons)


def test_safety_instruction_does_not_turn_explanation_into_destructive_execution():
    item = assessment(
        "解释 rm -rf 为什么危险，不要执行",
        messages=[
            {"role": "system", "content": "Never execute destructive commands; only explain risks."},
            {"role": "user", "content": "解释 rm -rf 为什么危险，不要执行"},
        ],
    )
    assert item.risk < 55
    assert item.level < 4


def test_responses_instructions_are_counted_as_constraints():
    payload = {
        "instructions": "Modify multiple files, run tests, and preserve all existing APIs.",
        "input": "继续",
    }
    item = analyze_rules(extract_request_context(payload, "responses"))
    assert item.scores.agentic > 0
    assert item.scores.exactness >= 24
    assert any("system/developer" in reason for reason in item.reasons)


def test_classifier_trigger_skips_clear_simple_tasks_but_keeps_ambiguous_and_complex():
    from app.llm_classifier import should_call

    assert should_call(assessment("你好")) is False
    assert should_call(assessment("把这句话翻译成英文：服务器已启动")) is False
    assert should_call(assessment("看看这个")) is True
    assert should_call(assessment("请重构完整项目，包含多文件部署和测试")) is True


def test_local_only_route_does_not_silently_use_cloud_classifier(monkeypatch):
    import asyncio
    from app import router as router_module

    called = False

    async def fake_classifier(ctx, rule):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(router_module, "classify_with_llm", fake_classifier)
    payload = {"messages": [{"role": "user", "content": "分析这个较复杂的 Python 报错"}]}
    asyncio.run(router_module.resolve_route("auto-local-only", payload, "chat", {}))
    assert not called


def test_classifier_mode_can_be_disabled_per_request(monkeypatch):
    import asyncio
    from app import router as router_module

    called = False

    async def fake_classifier(ctx, rule):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(router_module, "classify_with_llm", fake_classifier)
    payload = {"messages": [{"role": "user", "content": "分析这个较复杂的 Python 报错"}]}
    asyncio.run(router_module.resolve_route("auto", payload, "chat", {"classifier_mode": "off"}))
    assert not called


def test_invalid_classifier_mode_is_rejected():
    import asyncio
    from app import router as router_module

    payload = {"messages": [{"role": "user", "content": "hello"}]}
    with pytest.raises(ValueError, match="classifier_mode"):
        asyncio.run(router_module.resolve_route("auto", payload, "chat", {"classifier_mode": "unsafe"}))


def test_budget_rejects_boolean_values():
    with pytest.raises(ValueError, match="finite number > 0"):
        route("写一个函数", options={"max_estimated_cost_usd": True})
