"""Load context node: fetches deterministic fast-path snapshot for a hold_id."""

from src.tribunal.protocols import HoldContextLoader
from src.tribunal.state import InvestigationState


async def load_context_node(
    state: InvestigationState,
    loader: HoldContextLoader | None = None,
) -> dict[str, object]:
    """Refresh fast_path snapshot from HoldContextLoader if provided."""
    if loader is None:
        return {}
    evaluation_id, snapshot = await loader.load_hold_context(state.hold_id)
    return {
        "evaluation_id": evaluation_id,
        "fast_path": snapshot,
    }
