"""The get_baseline_summary MCP tool backed by PostgreSQL with seeded demo fallback."""

import math
from datetime import UTC, datetime, timedelta

from fastmcp import FastMCP
from sqlalchemy import select

from src.engine.evaluator import hash_vpa
from src.mcp_server.audit import record_tool_audit
from src.mcp_server.schemas import BaselineSummary
from src.state.db import get_db_session
from src.state.models import PaymentEvaluation


async def fetch_baseline_summary(payer_vpa: str) -> BaselineSummary:
    """Compute 90-day behavioral baseline from Postgres, or return seeded demo baseline."""
    payer_hash = hash_vpa(payer_vpa)
    since = datetime.now(UTC) - timedelta(days=90)

    amounts: list[int] = []
    distinct_payees: set[str] = set()
    try:
        async with get_db_session() as session:
            stmt = select(
                PaymentEvaluation.amount_paise, PaymentEvaluation.payee_vpa_hash
            ).where(
                PaymentEvaluation.payer_vpa_hash == payer_hash,
                PaymentEvaluation.created_at >= since,
            )
            rows = (await session.execute(stmt)).all()
            amounts = [int(r[0]) for r in rows]
            distinct_payees = {str(r[1]) for r in rows}
    except Exception:
        amounts = []

    if not amounts:
        # Deterministic seeded demo profile for test users with no prior DB history
        seed = int(payer_hash[:4], 16) % 5
        result = BaselineSummary(
            sample_count=24 + seed,
            amount_mean_paise=250_000,
            amount_std_paise=95_000,
            known_payee_count=6 + seed,
            active_hours_start=8,
            active_hours_end=22,
            is_cold_start=False,
            data_source="seeded_demo",
        )
    else:
        n = len(amounts)
        mean = sum(amounts) / n
        variance = sum((a - mean) ** 2 for a in amounts) / n
        std = max(10_000, int(math.sqrt(variance)))
        result = BaselineSummary(
            sample_count=n,
            amount_mean_paise=int(mean),
            amount_std_paise=std,
            known_payee_count=len(distinct_payees),
            active_hours_start=8,
            active_hours_end=22,
            is_cold_start=n < 5,
            data_source="postgres",
        )

    await record_tool_audit(
        tool_name="get_baseline_summary",
        result=result,
        args={"payer_vpa_hash": payer_hash[:12]},
    )
    return result


def register(mcp: FastMCP) -> None:
    @mcp.tool
    async def get_baseline_summary(payer_vpa: str) -> BaselineSummary:
        """Return 90-day behavioral baseline stats for the payer."""
        return await fetch_baseline_summary(payer_vpa)
