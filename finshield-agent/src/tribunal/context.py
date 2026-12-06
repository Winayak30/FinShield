"""Token-budgeted context builder with tabular compaction (FR-903)."""

from dataclasses import dataclass

from src.tribunal.state import InvestigationState


@dataclass(frozen=True)
class CompactedContext:
    """Compact, token-budgeted representation of investigation context."""

    table_summary: str
    delimited_memo: str
    estimated_tokens: int
    truncated: bool = False


def _estimate_tokens(text: str) -> int:
    """Fast deterministic token approximation (~4 chars per token)."""
    return max(1, (len(text) + 3) // 4)


def build_agent_context(
    state: InvestigationState,
    *,
    max_tokens: int = 1200,
    extra_rows: list[tuple[str, str]] | None = None,
) -> CompactedContext:
    """Build a tabular-compacted context within the per-investigation token budget."""
    fp = state.fast_path
    sanitized = state.sanitized

    rows: list[tuple[str, str]] = [
        ("hold_id", state.hold_id),
        ("amount_inr", f"{fp.amount_paise / 100:,.2f}"),
        ("fast_path_verdict", fp.verdict.value),
        ("fast_path_risk", f"{fp.risk_score:.2f}"),
        ("compromise", fp.compromise_classification),
        ("injection_flagged", str(state.injection_flagged)),
        ("payer", sanitized.masked_payer_vpa if sanitized else "[MASKED]"),
        ("payee", sanitized.masked_payee_vpa if sanitized else "[MASKED]"),
        ("reasons", "; ".join(fp.reasons[:5]) if fp.reasons else "none"),
    ]
    if extra_rows:
        rows.extend(extra_rows)

    lines = ["| field | value |", "|---|---|"]
    for key, val in rows:
        lines.append(f"| {key} | {val} |")
    table = "\n".join(lines)

    memo = sanitized.delimited_memo if sanitized else "<untrusted_memo>\n</untrusted_memo>"
    total_tokens = _estimate_tokens(table) + _estimate_tokens(memo)
    truncated = False

    if total_tokens > max_tokens:
        # Preserve the table and truncate the untrusted memo body within budget.
        remaining_chars = max(64, (max_tokens - _estimate_tokens(table)) * 4)
        inner = memo.replace("<untrusted_memo>", "").replace("</untrusted_memo>", "").strip()
        memo = f"<untrusted_memo>\n{inner[:remaining_chars]}...\n</untrusted_memo>"
        total_tokens = _estimate_tokens(table) + _estimate_tokens(memo)
        truncated = True

    return CompactedContext(
        table_summary=table,
        delimited_memo=memo,
        estimated_tokens=total_tokens,
        truncated=truncated,
    )
