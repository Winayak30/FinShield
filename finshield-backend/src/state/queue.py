"""ARQ Redis queue producer for dispatching HOLD investigations to finshield-agent."""

import asyncio
from typing import Any

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings

from src.core.config import settings


class InvestigationQueueProducer:
    """Enqueues asynchronous tribunal investigation jobs into Redis via ARQ."""

    def __init__(self, redis_url: str | None = None) -> None:
        self._redis_url = redis_url or settings.redis_url
        self._pool: ArqRedis | None = None

    def set_pool(self, pool: Any) -> None:
        self._pool = pool

    async def connect(self, timeout_s: float = 0.15) -> ArqRedis | None:
        if self._pool is not None:
            return self._pool
        try:
            self._pool = await asyncio.wait_for(
                create_pool(RedisSettings.from_dsn(self._redis_url)),
                timeout=timeout_s,
            )
        except Exception:
            self._pool = None
        return self._pool

    async def close(self) -> None:
        if self._pool is not None and hasattr(self._pool, "close"):
            await self._pool.close()
            self._pool = None

    async def enqueue_investigation(
        self,
        *,
        hold_id: str,
        evaluation_id: str,
        payload: dict[str, Any],
        timeout_s: float = 0.06,
    ) -> bool:
        """Enqueue `run_investigation_job` in ARQ. Returns True if queued, else False."""
        pool = self._pool
        if pool is None:
            pool = await self.connect(timeout_s=timeout_s)
        if pool is None:
            return False
        try:
            await asyncio.wait_for(
                pool.enqueue_job(
                    "run_investigation_job",
                    hold_id=hold_id,
                    evaluation_id=evaluation_id,
                    **payload,
                    _job_id=f"investigate:{hold_id}",
                ),
                timeout=timeout_s,
            )
            return True
        except Exception:
            return False
