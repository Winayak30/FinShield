"""Output guard node: blocks legal claims, financial advice, and named accusations (FR-804)."""

import re
from dataclasses import dataclass

from src.tribunal.state import InvestigationState, NomineeBrief

_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "LEGAL_CLAIM",
        re.compile(
            r"\b(we\s+guarantee|legally\s+liable|full\s+legal\s+protection|we\s+promise\s+refund)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "FINANCIAL_ADVICE",
        re.compile(
            r"\b(invest\s+in|buy\s+crypto|purchase\s+shares|guaranteed\s+returns)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "NAMED_ACCUSATION",
        re.compile(
            r"\b(is\s+a\s+(?:thief|criminal|scammer|fraudster)|con\s+artist\s+named)\b",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class OutputGuardResult:
    """Result of checking a NomineeBrief against FR-804 guardrails."""

    ok: bool
    violations: list[str]


def check_brief_guardrails(brief: NomineeBrief) -> OutputGuardResult:
    """Validate all text fields of NomineeBrief against forbidden output patterns."""
    texts = [
        *brief.reasons,
        brief.summary.get("en", ""),
        brief.summary.get("hi", ""),
        brief.call_first_prompt,
    ]
    combined = "\n".join(texts)
    violations = [
        label for label, pattern in _FORBIDDEN_PATTERNS if pattern.search(combined)
    ]
    return OutputGuardResult(ok=len(violations) == 0, violations=violations)


def output_guard_node(state: InvestigationState) -> tuple[bool, list[str]]:
    """Check state.brief; returns (ok, violations)."""
    if state.brief is None:
        return False, ["MISSING_BRIEF"]
    result = check_brief_guardrails(state.brief)
    return result.ok, result.violations
