"""ExplainerAgent: produces plain-language bilingual NomineeBrief (no MCP tools)."""

import json

from src.tribunal.harness import LLMHarness, ModelTier
from src.tribunal.prompts.system_prompts import EXPLAINER_SYSTEM_PROMPT
from src.tribunal.state import InvestigationState, NomineeBrief


async def run_explainer_agent(
    state: InvestigationState,
    *,
    harness: LLMHarness,
    model_tier: ModelTier = "light",
) -> NomineeBrief:
    """Generate a bilingual NomineeBrief from validated, merged findings (no tools)."""
    payload = {
        "amount_inr": state.fast_path.amount_paise / 100,
        "payee": state.sanitized.masked_payee_vpa if state.sanitized else "[PAYEE]",
        "final_risk": state.final_risk,
        "fast_path_reasons": state.fast_path.reasons,
        "injection_flagged": state.injection_flagged,
        "social": state.social.model_dump(mode="json") if state.social else None,
        "device": state.device.model_dump(mode="json") if state.device else None,
    }

    return await harness.invoke(
        agent_name="explainer_agent",
        system_prompt=EXPLAINER_SYSTEM_PROMPT,
        user_prompt=json.dumps(payload, sort_keys=True),
        response_schema=NomineeBrief,
        model_tier=model_tier,
        cache_key="explainer_v1",
    )
