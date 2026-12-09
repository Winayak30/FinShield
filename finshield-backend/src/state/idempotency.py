"""Redis-backed idempotency store keyed by idempotency_key + canonical input_hash."""

import asyncio
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.errors import AppError
from src.schemas import PaymentResponse
from src.state.models import PaymentEvaluation


class IdempotencyStore:
    """Checks and caches PaymentResponse by idempotency_key using Redis with DB fallback."""

    def __init__(self, redis_client: Any = None, ttl_seconds: int | None = None) -> None:
        self._redis = redis_client
        self._ttl_seconds = ttl_seconds or settings.idempotency_ttl_seconds

    def set_redis(self, redis_client: Any) -> None:
        self._redis = redis_client

    async def lookup(
        self,
        *,
        idempotency_key: str,
        input_hash: str,
        db_session: AsyncSession | None = None,
        timeout_s: float = 0.08,
    ) -> PaymentResponse | None:
        """Return cached PaymentResponse if key+hash match; raise 409 on hash mismatch."""
        redis_key = f"idem:{idempotency_key}"
        if self._redis is not None:
            try:
                raw = await asyncio.wait_for(self._redis.get(redis_key), timeout=timeout_s)
                if raw is not None:
                    data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                    if data["input_hash"] != input_hash:
                        raise AppError(
                            409,
                            "IDEMPOTENCY_CONFLICT",
                            "idempotency_key was already used with different payment inputs",
                        )
                    return PaymentResponse.model_validate(data["response"])
            except (AppError, TimeoutError, ConnectionError, OSError):
                raise
            except Exception:
                # Unexpected serialization error falls through to DB lookup
                pass

        if db_session is not None:
            stmt = (
                select(PaymentEvaluation)
                .where(PaymentEvaluation.idempotency_key == idempotency_key)
                .limit(1)
            )
            res = await asyncio.wait_for(db_session.execute(stmt), timeout=timeout_s)
            existing = res.scalar_one_or_none()
            if existing is not None:
                if existing.input_hash != input_hash:
                    raise AppError(
                        409,
                        "IDEMPOTENCY_CONFLICT",
                        "idempotency_key was already used with different payment inputs",
                    )
                if existing.response_json:
                    return PaymentResponse.model_validate(existing.response_json)

        return None

    async def store(
        self,
        *,
        idempotency_key: str,
        input_hash: str,
        response: PaymentResponse,
        timeout_s: float = 0.05,
    ) -> None:
        """Cache response in Redis (`SET idem:<key> ... NX EX <ttl>`)."""
        if self._redis is None:
            return
        payload = json.dumps(
            {"input_hash": input_hash, "response": response.model_dump(mode="json")}
        )
        try:
            await asyncio.wait_for(
                self._redis.set(
                    f"idem:{idempotency_key}",
                    payload,
                    ex=self._ttl_seconds,
                    nx=True,
                ),
                timeout=timeout_s,
            )
        except Exception:
            pass
