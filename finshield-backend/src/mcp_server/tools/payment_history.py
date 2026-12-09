"""The get_payment_history_summary MCP tool backed by PostgreSQL with seeded demo fallback."""

from datetime import UTC, datetime, timedelta

from fastmcp import FastMCP
from sqlalchemy import func, select

from src.engine.evaluator import hash_vpa
from src.mcp_server.audit import record_tool_audit
from src.mcp_server.schemas import PaymentHistorySummary
from src.state.db import get_db_session
from src.state.models import Hold, PaymentEvaluation


async def fetch_payment_history_summary(payer_vpa: str) -> PaymentHistorySummary:
    """Return 30-day aggregated payment history from Postgres with seeded demo fallback."""
    payer_hash = hash_vpa(payer_vpa)
    since_30d = datetime.now(UTC) - timedelta(days=30)
    since_7d = datetime.now(UTC) - timedelta(days=7)

    amounts: list[int] = []
    recent_holds = 0
    new_payee_7d = 0
    try:
        async with get_db_session() as session:
            ev_stmt = select(
                PaymentEvaluation.amount_paise,
                PaymentEvaluation.created_at,
                PaymentEvaluation.payee_vpa_hash,
            ).where(
                PaymentEvaluation.payer_vpa_hash == payer_hash,
                PaymentEvaluation.created_at >= since_30d,
            )
            rows = (await session.execute(ev_stmt)).all()
            amounts = [int(r[0]) for r in rows]
            seen_payees: set[str] = set()
            for _, created_at, p_hash in rows:
                dt = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
                if dt >= since_7d and p_hash not in seen_payees:
                    new_payee_7d += 1
                seen_payees.add(str(p_hash))

            hold_stmt = (
                select(func.count())
                .select_from(Hold)
                .join(PaymentEvaluation, Hold.evaluation_id == PaymentEvaluation.evaluation_id)
                .where(
                    PaymentEvaluation.payer_vpa_hash == payer_hash,
                    Hold.created_at >= since_30d,
                )
            )
            recent_holds = int((await session.execute(hold_stmt)).scalar() or 0)
    except Exception:
        amounts = []

    if not amounts:
        result = PaymentHistorySummary(
            total_tx_30d=12,
            total_amount_paise_30d=2_400_000,
            new_payee_tx_7d=1,
            recent_hold_count_30d=0,
            avg_amount_paise_30d=200_000,
            data_source="seeded_demo",
        )
    else:
        total_amt = sum(amounts)
        n = len(amounts)
        result = PaymentHistorySummary(
            total_tx_30d=n,
            total_amount_paise_30d=total_amt,
            new_payee_tx_7d=new_payee_7d,
            recent_hold_count_30d=recent_holds,
            avg_amount_paise_30d=total_amt // n,
            data_source="postgres",
        )

    await record_tool_audit(
        tool_name="get_payment_history_summary",
        result=result,
        args={"payer_vpa_hash": payer_hash[:12]},
    )
    return result


def register(mcp: FastMCP) -> None:
    @mcp.tool
    async def get_payment_history_summary(payer_vpa: str) -> PaymentHistorySummary:
        """Return 30-day aggregated payment history (no raw PII rows)."""
        return await fetch_payment_history_summary(payer_vpa)
