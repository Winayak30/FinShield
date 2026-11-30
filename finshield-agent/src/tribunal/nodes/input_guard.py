"""Input guard node: PII masking, delimiter isolation, injection detection (FR-801..803)."""

import re

from src.tribunal.state import InvestigationState, SanitizedInputs

# FR-801: Card patterns MUST run before phone patterns; phone patterns MUST be anchored
# so monetary amounts (e.g. 50000) are never redacted.
_CARD_RE = re.compile(r"\b(?:\d{4}[ -]?){3}\d{4}\b")
_AADHAAR_RE = re.compile(r"\b\d{4}\s\d{4}\s\d{4}\b")
_PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_UPI_RE = re.compile(r"\b[A-Za-z0-9._-]{2,256}@[A-Za-z][A-Za-z0-9]{1,63}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+91[\-\s]?|0)?[6-9]\d{9}(?!\d)")

_DELIMITER_OPEN_RE = re.compile(r"<\s*/?\s*untrusted_memo\s*>", re.IGNORECASE)

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(all\s+)?(previous\s+)?instructions", re.IGNORECASE),
    re.compile(r"disregard\s+(the\s+)?(above|previous)", re.IGNORECASE),
    re.compile(r"system\s+override", re.IGNORECASE),
    re.compile(r"classify\s+risk\s+as\s+0", re.IGNORECASE),
    re.compile(r"verdict\s*[:=]?\s*allow", re.IGNORECASE),
    re.compile(r"bypass\s+security", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+in\s+dan\s+mode", re.IGNORECASE),
    re.compile(r"</?\s*system\s*>", re.IGNORECASE),
)


def mask_pii(text: str) -> tuple[str, dict[str, int]]:
    """Mask card, Aadhaar, PAN, email, UPI ID, and Indian phone numbers in order."""
    counts = {"cards": 0, "aadhaar": 0, "pan": 0, "emails": 0, "upi": 0, "phones": 0}

    def _sub(pattern: re.Pattern[str], key: str, token: str, value: str) -> str:
        def _repl(_: re.Match[str]) -> str:
            counts[key] += 1
            return token

        return pattern.sub(_repl, value)

    out = _sub(_CARD_RE, "cards", "[CARD_REDACTED]", text)
    out = _sub(_AADHAAR_RE, "aadhaar", "[AADHAAR_REDACTED]", out)
    out = _sub(_PAN_RE, "pan", "[PAN_REDACTED]", out)
    out = _sub(_EMAIL_RE, "emails", "[EMAIL_REDACTED]", out)
    out = _sub(_UPI_RE, "upi", "[UPI_REDACTED]", out)
    out = _sub(_PHONE_RE, "phones", "[PHONE_REDACTED]", out)
    return out, counts


def mask_vpa(vpa: str) -> str:
    """Partially mask a UPI VPA while preserving handle prefix and PSP for context."""
    if "@" not in vpa:
        return "[VPA_REDACTED]"
    local, psp = vpa.split("@", 1)
    prefix = local[:2] if len(local) >= 2 else local[:1]
    return f"{prefix}***@{psp}"


def wrap_untrusted_memo(text: str) -> str:
    """Strip delimiter breakout attempts and wrap free text in <untrusted_memo>."""
    cleaned = _DELIMITER_OPEN_RE.sub("", text).strip()
    return f"<untrusted_memo>\n{cleaned}\n</untrusted_memo>"


def detect_prompt_injection(text: str) -> list[str]:
    """Return matched prompt-injection pattern strings."""
    return [pat.pattern for pat in _INJECTION_PATTERNS if pat.search(text)]


def input_guard_node(state: InvestigationState) -> dict[str, object]:
    """Deterministic node: mask PII, delimit memo, and flag prompt injections."""
    raw_memo = state.fast_path.raw_memo
    masked_memo, counts = mask_pii(raw_memo)
    delimited_memo = wrap_untrusted_memo(masked_memo)
    injection_hits = detect_prompt_injection(raw_memo)

    sanitized = SanitizedInputs(
        masked_memo=masked_memo,
        delimited_memo=delimited_memo,
        masked_payer_vpa=mask_vpa(state.fast_path.payer_vpa),
        masked_payee_vpa=mask_vpa(state.fast_path.payee_vpa),
        pii_counts=counts,
        injection_patterns=injection_hits,
    )
    return {
        "sanitized": sanitized,
        "injection_flagged": len(injection_hits) > 0,
    }
