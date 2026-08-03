from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


Effort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]


class Message(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: str
    content: Any = None


class ChatRequest(BaseModel):
    """Chat Completions request. Unknown fields are preserved and proxied."""

    model_config = ConfigDict(extra="allow")
    model: str = Field(default="auto", min_length=1, max_length=256)
    messages: list[Message] = Field(min_length=1, max_length=10000)
    stream: bool = False
    metadata: dict[str, Any] | None = None
    tools: list[dict[str, Any]] | None = None
    max_tokens: int | None = Field(default=None, ge=1)
    max_completion_tokens: int | None = Field(default=None, ge=1)

    @field_validator("model")
    @classmethod
    def normalize_model(cls, value: str) -> str:
        value = value.strip()
        if not value or "\r" in value or "\n" in value:
            raise ValueError("model must be a non-empty single-line identifier")
        return value

    @field_validator("max_tokens", "max_completion_tokens", mode="before")
    @classmethod
    def reject_boolean_token_fields(cls, value: Any, info: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError(f"{info.field_name} must be a positive integer")
        return value


class ResponseRequest(BaseModel):
    """Responses-compatible request. Unknown fields are preserved and proxied."""

    model_config = ConfigDict(extra="allow")
    model: str = Field(default="auto", min_length=1, max_length=256)
    input: Any
    stream: bool = False
    instructions: str | None = Field(default=None, max_length=2_000_000)
    metadata: dict[str, Any] | None = None
    tools: list[dict[str, Any]] | None = None
    max_output_tokens: int | None = Field(default=None, ge=1)
    background: bool = False

    @field_validator("input")
    @classmethod
    def input_must_not_be_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("input must not be null")
        return value

    @field_validator("model")
    @classmethod
    def normalize_model(cls, value: str) -> str:
        value = value.strip()
        if not value or "\r" in value or "\n" in value:
            raise ValueError("model must be a non-empty single-line identifier")
        return value

    @field_validator("max_output_tokens", mode="before")
    @classmethod
    def reject_boolean_token_field(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("max_output_tokens must be a positive integer")
        return value


class AnthropicRequest(BaseModel):
    """Anthropic Messages request used by Claude Code and compatible clients."""

    model_config = ConfigDict(extra="allow")
    model: str = Field(default="auto", min_length=1, max_length=256)
    messages: list[Message] = Field(min_length=1, max_length=10000)
    max_tokens: int = Field(ge=1)
    system: Any = None
    stream: bool = False
    metadata: dict[str, Any] | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: dict[str, Any] | None = None

    @field_validator("model")
    @classmethod
    def normalize_model(cls, value: str) -> str:
        value = value.strip()
        if not value or "\r" in value or "\n" in value:
            raise ValueError("model must be a non-empty single-line identifier")
        return value

    @field_validator("max_tokens", mode="before")
    @classmethod
    def reject_boolean_token_field(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("max_tokens must be a positive integer")
        return value


class CapabilityScores(BaseModel):
    general: int = Field(ge=0, le=100, default=30)
    reasoning: int = Field(ge=0, le=100, default=20)
    coding: int = Field(ge=0, le=100, default=0)
    research: int = Field(ge=0, le=100, default=0)
    tool_use: int = Field(ge=0, le=100, default=0)
    agentic: int = Field(ge=0, le=100, default=0)
    exactness: int = Field(ge=0, le=100, default=25)
    instruction_following: int = Field(ge=0, le=100, default=35)


class TaskAssessment(BaseModel):
    level: int = Field(ge=0, le=5)
    complexity_score: int = Field(ge=0, le=100)
    confidence: float = Field(ge=0.0, le=1.0)
    task_type: str
    scores: CapabilityScores
    risk: int = Field(ge=0, le=100)
    ambiguity: int = Field(ge=0, le=100)
    estimated_input_tokens: int = Field(ge=0)
    routing_input_tokens: int = Field(ge=0, default=0)
    requested_output_tokens: int = Field(ge=0)
    output_limit_explicit: bool = False
    total_context_tokens: int = Field(ge=0)
    needs_vision: bool = False
    needs_files: bool = False
    needs_audio: bool = False
    needs_tools: bool = False
    requires_tools: bool = False
    output_modality: Literal["text", "image", "video", "audio"] = "text"
    requested_tools: list[str] = Field(default_factory=list)
    requested_tool_types: list[str] = Field(default_factory=list)
    mutating_tools: list[str] = Field(default_factory=list)
    continuation: bool = False
    simple_task: bool = False
    rule_floor: int = Field(ge=0, le=5, default=0)
    source: str = "rules"
    classifier_model: str | None = None
    reasons: list[str] = Field(default_factory=list)


class CandidateScore(BaseModel):
    model_alias: str
    provider: str
    upstream_model: str
    reasoning_effort: Effort
    suitability: float = Field(ge=0.0, le=1.5)
    quality_score: float = Field(ge=0.0, le=1.5)
    utility_score: float
    cost_score: float = Field(ge=0.0, le=1.0)
    latency_score: float = Field(ge=0.0, le=1.0)
    capability_margin: float
    effort_adequacy: float = Field(ge=0.0, le=1.0)
    estimated_cost_usd: float = Field(ge=0.0)
    estimated_cost_upper_usd: float = Field(ge=0.0)
    reserved_output_tokens: int = Field(ge=0)
    context_utilization: float = Field(ge=0.0)
    endpoint: str
    reasons: list[str] = Field(default_factory=list)


class RouteDecision(BaseModel):
    level: int = Field(ge=0, le=5)
    score: int = Field(ge=0, le=100)
    task_type: str
    model_alias: str
    provider: str
    upstream_model: str
    reasoning_effort: Effort
    requires_confirmation: bool
    confirmation_reasons: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    selection_mode: str
    classifier_model: str | None = None
    assessment: TaskAssessment
    candidate_scores: list[CandidateScore] = Field(default_factory=list)
    fallback_candidates: list[CandidateScore] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class ConfirmRequest(BaseModel):
    request_id: str = Field(pattern=r"^amg_[0-9a-f]{16,64}$", max_length=68)
    action: Literal["approve", "downgrade", "cancel"] = "approve"
    selected_model: str | None = Field(default=None, min_length=1, max_length=256)
    selected_reasoning_effort: Effort | None = None

    @field_validator("selected_model")
    @classmethod
    def normalize_selected_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or "\r" in value or "\n" in value:
            raise ValueError("selected_model must be a non-empty single-line identifier")
        return value
