"""Typed frozen state and agent output schemas for the FinShield Tribunal (FR-505, FR-506)."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Verdict(StrEnum):
    ALLOW = "ALLOW"
    STEP_UP = "STEP_UP"
    HOLD = "HOLD"
    BLOCK = "BLOCK"


class Flag(StrEnum):
    """Structured risk flags emitted by specialist analysts."""

    COACHING_LANGUAGE = "COACHING_LANGUAGE"
    URGENCY = "URGENCY"
    DIGITAL_ARREST = "DIGITAL_ARREST"
    REMOTE_TOOL = "REMOTE_TOOL"
    SCREEN_SHARE = "SCREEN_SHARE"
    ACTIVE_CALL = "ACTIVE_CALL"
    ACCESSIBILITY_ABUSE = "ACCESSIBILITY_ABUSE"
    NEW_PAYEE = "NEW_PAYEE"
    AMOUNT_ANOMALY = "AMOUNT_ANOMALY"
    PROMPT_INJECTION = "PROMPT_INJECTION"


class FastPathSnapshot(BaseModel):
    """Immutable snapshot of the deterministic fast-path evaluation."""

    model_config = ConfigDict(frozen=True)

    verdict: Verdict
    risk_score: float = Field(..., ge=0.0, le=1.0)
    reasons: list[str] = Field(default_factory=list)
    factors: dict[str, float] = Field(default_factory=dict)
    compromise_classification: Literal["NONE", "SUSPECTED", "CONFIRMED"] = "NONE"
    compromise_rationale: list[str] = Field(default_factory=list)
    input_hash: str
    policy_version: str
    payer_vpa: str
    payee_vpa: str
    amount_paise: int = Field(..., gt=0)
    raw_memo: str = ""
    device_signals: dict[str, object] = Field(default_factory=dict)


class SanitizedInputs(BaseModel):
    """PII-masked and delimiter-isolated inputs safe for LLM context."""

    model_config = ConfigDict(frozen=True)

    masked_memo: str
    delimited_memo: str
    masked_payer_vpa: str
    masked_payee_vpa: str
    pii_counts: dict[str, int] = Field(default_factory=dict)
    injection_patterns: list[str] = Field(default_factory=list)


class ToolCallRef(BaseModel):
    """Reference to an audited MCP tool call for grounding specialist claims."""

    model_config = ConfigDict(frozen=True)

    call_id: str
    tool: str
    result_hash: str


class AnalystFinding(BaseModel):
    """Structured output produced by a specialist analyst agent (FR-505)."""

    model_config = ConfigDict(frozen=True)

    agent: Literal["social_engineering", "device_compromise"]
    risk: float = Field(..., ge=0.0, le=1.0)
    confidence: float = Field(..., ge=0.0, le=1.0)
    flags: list[Flag] = Field(default_factory=list)
    reasoning: str
    evidence: list[ToolCallRef] = Field(default_factory=list)


class ReviewIssue(BaseModel):
    """A single validation or grounding issue identified by the ReviewerAgent."""

    model_config = ConfigDict(frozen=True)

    target_agent: Literal["social_engineering", "device_compromise"]
    kind: Literal["SCHEMA", "UNGROUNDED_CLAIM", "INCONSISTENT", "ROLE_VIOLATION", "OTHER"]
    detail: str


class ReviewVerdict(BaseModel):
    """Structured validation verdict produced by the ReviewerAgent."""

    model_config = ConfigDict(frozen=True)

    passed: bool
    issues: list[ReviewIssue] = Field(default_factory=list)
    retry_targets: list[Literal["social_engineering", "device_compromise"]] = Field(
        default_factory=list
    )


class NomineeBrief(BaseModel):
    """Plain-language brief presented to the trusted nominee (FR-1503, FR-1504)."""

    model_config = ConfigDict(frozen=True)

    reasons: list[str]
    summary: dict[Literal["en", "hi"], str]
    call_first_prompt: str
    requires_ack: bool = True
    independently_reviewed: bool = True


class InvestigationState(BaseModel):
    """Frozen LangGraph state passed across tribunal nodes (FR-506)."""

    model_config = ConfigDict(frozen=True)

    investigation_id: str
    hold_id: str
    evaluation_id: str

    fast_path: FastPathSnapshot
    sanitized: SanitizedInputs | None = None
    injection_flagged: bool = False

    social: AnalystFinding | None = None
    device: AnalystFinding | None = None
    review: ReviewVerdict | None = None
    attempts: dict[str, int] = Field(default_factory=dict)

    final_risk: float | None = None
    brief: NomineeBrief | None = None
    status: Literal["RUNNING", "COMPLETED", "FALLBACK", "ESCALATED"] = "RUNNING"
