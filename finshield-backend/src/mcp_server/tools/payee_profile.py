"""The get_payee_profile MCP tool backed by PostgreSQL with seeded demo fallback."""

from fastmcp import FastMCP
from sqlalchemy import func, select

from src.core.logging import mask_vpa
from src.engine.evaluator import BLACKLISTED_PAYEES, hash_vpa
from src.mcp_server.audit import record_tool_audit
from src.mcp_server.schemas import PayeeProfile
from src.state.db import get_db_session
from src.state.models import PaymentEvaluation

_SEEDED_KNOWN_PAYEES = frozenset({"apartment-rent@icici", "utilities@okaxis"})


async def fetch_payee_profile(payer_vpa: str, payee_vpa: str) -> PayeeProfile:
    """Return payee familiarity and risk flags from Postgres (with seeded demo fallback)."""
    payer_hash = hash_vpa(payer_vpa)
    payee_hash = hash_vpa(payee_vpa)
    payee_lower = payee_vpa.strip().lower()

    prior_count = 0
    data_source = "postgres"
    try:
        async with get_db_session() as session:
            stmt = select(func.count()).select_from(PaymentEvaluation).where(
                PaymentEvaluation.payer_vpa_hash == payer_hash,
                PaymentEvaluation.payee_vpa_hash == payee_hash,
                PaymentEvaluation.verdict == "ALLOW",
            )
            prior_count = int((await session.execute(stmt)).scalar() or 0)
    except Exception:
        prior_count = 0

    if prior_count == 0 and payee_lower in _SEEDED_KNOWN_PAYEES:
        prior_count = 4
        data_source = "seeded_demo"

    blacklisted = payee_lower in BLACKLISTED_PAYEES or payee_lower.startswith(
        ("scammer", "fraud-", "mule-")
    )
    known = prior_count > 0
    flags: list[str] = []
    if not known:
        flags.append("first_time_payee")
    if blacklisted:
        flags.append("sanctioned_or_blacklisted")

    result = PayeeProfile(
        payee_vpa_masked=mask_vpa(payee_vpa),
        known_to_payer=known,
        prior_tx_count=prior_count,
        blacklisted=blacklisted,
        risk_flags=flags,
        data_source=data_source,
    )
    await record_tool_audit(
        tool_name="get_payee_profile",
        result=result,
        args={"payee_vpa_hash": payee_hash[:12]},
    )
    return result


def register(mcp: FastMCP) -> None:
    @mcp.tool
    async def get_payee_profile(payer_vpa: str, payee_vpa: str) -> PayeeProfile:
        """Return payee familiarity and blacklist status for a payer-payee pair."""
        return await fetch_payee_profile(payer_vpa, payee_vpa)
