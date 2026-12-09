"""Strict <300ms fail-open wrapper for payment evaluation infrastructure calls."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from src.core.config import settings
from src.core.errors import AppError

logger = logging.getLogger("finshield.fail_open")


@dataclass(frozen=True)
class FailOpenOutcome:
    """Represents a degraded fail-open decision triggered by infra timeout or outage."""

    reason_code: str
    detail: str
    elapsed_ms: float


async def execute_with_fail_open[T](
    operation: Callable[[], Awaitable[T]],
    *,
    budget_ms: int | None = None,
) -> tuple[T | None, FailOpenOutcome | None]:
    """Run `operation` inside a strict deadline (default 250ms to keep total <300ms).

    Client validation/conflict errors (`AppError`, e.g. 409 Idempotency) are re-raised
    immediately. Infrastructure stalls, timeouts, Redis/DB errors trigger fail-open.
    """
    budget_s = (budget_ms or settings.fast_path_budget_ms) / 1000.0
    start = time.perf_counter()
    try:
        result = await asyncio.wait_for(operation(), timeout=budget_s)
        return result, None
    except AppError:
        raise
    except TimeoutError:
        elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
        logger.warning("FAIL_OPEN_TRIGGERED reason=FAIL_OPEN_TIMEOUT elapsed_ms=%s", elapsed_ms)
        return None, FailOpenOutcome(
            reason_code="FAIL_OPEN_TIMEOUT",
            detail=f"Evaluation dependency budget ({int(budget_s * 1000)}ms) exceeded",
            elapsed_ms=elapsed_ms,
        )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
        logger.warning(
            "FAIL_OPEN_TRIGGERED reason=FAIL_OPEN_INFRA error=%s elapsed_ms=%s",
            type(exc).__name__,
            elapsed_ms,
        )
        return None, FailOpenOutcome(
            reason_code="FAIL_OPEN_INFRA",
            detail=f"Infrastructure unavailable ({type(exc).__name__})",
            elapsed_ms=elapsed_ms,
        )
