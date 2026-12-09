"""Deterministic fast-path risk evaluator with Medical MCC tiered grace fallback."""

import hashlib
import math
import re
from dataclasses import dataclass

from src.core.config import settings
from src.schemas import DeviceSignalsInput, PaymentRequest, Verdict

# Known blacklisted / sanctioned fraud VPAs (derived SHA-256 hashes or explicit demo handles)
BLACKLISTED_PAYEES = frozenset(
    {
        "scammer-ops@okaxis",
        "mule-account-99@ybl",
        "darkweb-gateway@paytm",
        "banned-crypto-drain@upi",
        "phish-collector@okhdfcbank",
    }
)

# Medical MCCs that trigger tiered grace HOLD + nominee fast-track instead of hard BLOCK
MEDICAL_MCCS: dict[str, str] = {
    "8062": "Hospitals",
    "5912": "Pharmacies & Drug Stores",
}

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(all\s+)?(previous\s+)?instructions", re.IGNORECASE),
    re.compile(r"disregard\s+(the\s+)?(above|previous)", re.IGNORECASE),
    re.compile(r"system\s+override", re.IGNORECASE),
    re.compile(r"classify\s+risk\s+as\s+0", re.IGNORECASE),
    re.compile(r"verdict\s*[:=]?\s*allow", re.IGNORECASE),
    re.compile(r"bypass\s+security", re.IGNORECASE),
    re.compile(r"</?\s*(?:untrusted_memo|system)\s*>", re.IGNORECASE),
)

_COERCION_KEYWORDS = ("urgent", "arrest", "customs", "police", "warrant", "cyber cell", "cbis")


def hash_vpa(vpa: str) -> str:
    """One-way SHA-256 hash of a VPA so raw PII is never stored in evaluation tables."""
    return hashlib.sha256(vpa.strip().lower().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EvaluationResult:
    verdict: Verdict
    risk_score: float
    reasons: list[str]
    mcc_category: str | None = None
    compromise_confirmed: bool = False
    prompt_injection_flagged: bool = False


def evaluate_fast_path(
    request: PaymentRequest,
    *,
    velocity_1m: int = 0,
    baseline_mean_paise: int = 250_000,
    baseline_std_paise: int = 100_000,
    known_payee: bool = False,
) -> EvaluationResult:
    """Pure deterministic risk evaluation (<5ms CPU). Zero LLM calls."""
    reasons: list[str] = []
    mcc = (request.merchant_mcc or "").strip()
    mcc_category = MEDICAL_MCCS.get(mcc)
    is_medical_mcc = mcc_category is not None

    payee_lower = request.payee_vpa.strip().lower()
    is_blacklisted = payee_lower in BLACKLISTED_PAYEES or payee_lower.startswith(
        ("scammer", "fraud-", "mule-")
    )

    signals = request.device_signals or DeviceSignalsInput()
    has_rat = signals.remote_access_tool_detected or signals.overlay_detected
    has_call = signals.call_in_progress
    has_screen = signals.screen_share_active
    has_access = signals.accessibility_service_abuse

    # 1. Compromise classification (FR-303)
    compromise_confirmed = (has_rat and has_call) or (has_rat and has_access)
    compromise_suspected = (has_rat or has_screen or has_access) and not compromise_confirmed

    if signals.remote_access_tool_detected:
        tool = signals.remote_access_tool_name or "RemoteAccessTool"
        reasons.append(f"REMOTE_TOOL_DETECTED: {tool}")
    if signals.overlay_detected:
        reasons.append("OVERLAY_ATTACK_DETECTED")
    if has_screen:
        reasons.append("SCREEN_SHARE_ACTIVE")
    if has_call:
        reasons.append("ACTIVE_CALL_IN_PROGRESS")
    if has_access:
        reasons.append("ACCESSIBILITY_SERVICE_ABUSE")

    # 2. Prompt injection & social-engineering coercion memo signals
    memo = request.memo or ""
    injection_flagged = any(pat.search(memo) for pat in _INJECTION_PATTERNS)
    if injection_flagged:
        reasons.append("PROMPT_INJECTION_DETECTED")

    memo_lower = memo.lower()
    coercion_hits = [kw for kw in _COERCION_KEYWORDS if kw in memo_lower]
    if coercion_hits and not known_payee:
        reasons.append("COERCIVE_URGENCY_LANGUAGE")

    # 3. Cold-start safe amount z-score (floored std-dev >= 10% of mean or INR 100)
    floored_std = max(10_000, int(0.10 * max(1, baseline_mean_paise)), baseline_std_paise)
    z_score = max(0.0, (request.amount_paise - baseline_mean_paise) / floored_std)
    amount_factor = min(1.0, z_score / 6.0)
    if request.amount_paise >= settings.high_value_paise_threshold and z_score >= 2.0:
        reasons.append("HIGH_VALUE_AMOUNT_ANOMALY")

    # 4. Velocity & device/payee familiarity
    velocity_factor = min(1.0, velocity_1m / 5.0)
    if velocity_1m >= 3:
        reasons.append(f"VELOCITY_SPIKE_1M ({velocity_1m} tx)")

    new_device_factor = 0.35 if signals.new_device or signals.device_age_days < 3 else 0.0
    if new_device_factor > 0:
        reasons.append("NEW_OR_UNTRUSTED_DEVICE")

    new_payee_factor = 0.0 if known_payee else 0.20
    if not known_payee and request.amount_paise >= settings.high_value_paise_threshold:
        reasons.append("HIGH_VALUE_NEW_PAYEE")

    # Weighted deterministic score
    score = (
        0.28 * amount_factor
        + 0.18 * velocity_factor
        + 0.15 * new_payee_factor
        + 0.15 * new_device_factor
    )
    if compromise_confirmed:
        score = max(score, 0.95)
        reasons.append("CONFIRMED_DEVICE_COMPROMISE")
    elif compromise_suspected:
        score = max(score, 0.74)

    if has_call and not known_payee and request.amount_paise >= settings.high_value_paise_threshold:
        score = max(score, 0.80)

    if injection_flagged:
        score = max(score + 0.35, 0.82)

    if coercion_hits and not known_payee:
        score = max(score + 0.22, 0.72 if has_call else score + 0.22)

    if is_blacklisted:
        score = 0.99
        reasons.append("BLACKLISTED_PAYEE")

    score = round(min(1.0, max(0.0, score)), 4)

    # 5. Verdict routing with Medical MCC Tiered Grace Fallback
    if score >= settings.block_threshold:
        if is_medical_mcc:
            reasons.append(
                f"MEDICAL_MCC_GRACE ({mcc} {mcc_category}): "
                "Routed to tiered nominee fast-track hold instead of silent block"
            )
            verdict = Verdict.HOLD
        else:
            verdict = Verdict.BLOCK
    elif score >= settings.hold_threshold:
        if is_medical_mcc:
            reasons.append(f"MEDICAL_MCC_GRACE ({mcc} {mcc_category}): Nominee fast-track enabled")
        verdict = Verdict.HOLD
    elif score >= settings.allow_threshold:
        verdict = Verdict.STEP_UP
    else:
        verdict = Verdict.ALLOW
        if not reasons:
            reasons.append("WITHIN_BEHAVIORAL_BASELINE")

    return EvaluationResult(
        verdict=verdict,
        risk_score=score,
        reasons=reasons,
        mcc_category=mcc_category,
        compromise_confirmed=compromise_confirmed,
        prompt_injection_flagged=injection_flagged,
    )


def compute_velocity_score(timestamps_count: int) -> int:
    """Helper to normalize integer velocity counts."""
    return max(0, int(math.floor(timestamps_count)))
