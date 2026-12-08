"""Deterministic fallback explainer node (FR-507, Open Decision #2)."""

from src.tribunal.state import InvestigationState, NomineeBrief


def fallback_explainer_node(
    state: InvestigationState,
    *,
    escalated: bool = False,
) -> dict[str, object]:
    """Build a deterministic NomineeBrief from fast-path factors when LLM path degrades."""
    fp = state.fast_path
    amount_inr = fp.amount_paise / 100
    reasons = list(fp.reasons) if fp.reasons else ["Automated risk threshold exceeded"]
    if state.injection_flagged:
        reasons.append("Suspicious instruction-like text detected in payment memo")

    status_note = (
        "Not independently reviewed by AI tribunal; escalated to human analyst."
        if escalated
        else "Not independently reviewed; generated from deterministic risk signals."
    )
    payee = state.sanitized.masked_payee_vpa if state.sanitized else "[PAYEE]"
    en_summary = (
        f"Payment of INR {amount_inr:,.2f} to {payee} "
        f"was held (risk score {fp.risk_score:.2f}). {status_note}"
    )
    hi_summary = (
        f"INR {amount_inr:,.2f} का भुगतान सुरक्षा जांच के लिए रोका गया है "
        f"(जोखिम स्कोर {fp.risk_score:.2f})। {status_note}"
    )

    brief = NomineeBrief(
        reasons=reasons,
        summary={"en": en_summary, "hi": hi_summary},
        call_first_prompt=(
            "Call the payer on their known phone number before approving. "
            "Verify they are not on an active call or sharing their screen."
        ),
        requires_ack=True,
        independently_reviewed=False,
    )
    final_risk = state.final_risk if state.final_risk is not None else fp.risk_score
    return {
        "brief": brief,
        "final_risk": max(fp.risk_score, final_risk),
        "status": "ESCALATED" if escalated else "FALLBACK",
    }
