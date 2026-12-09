"""Redis-backed single-use nonce consumption to block token replay attacks."""

import asyncio
import time
from typing import Protocol

from src.core.errors import AppError


class RedisNonceClient(Protocol):
    """Minimal async Redis protocol for SET NX EX and GET."""

    async def set(
        self, name: str, value: str, *, ex: int | None = None, nx: bool = False
    ) -> object:
        ...

    async def get(self, name: str) -> object:
        ...


class InMemoryNonceStore:
    """Thread/async-safe single-use nonce store for local dev when Redis is absent."""

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def get(self, name: str) -> str | None:
        async with self._lock:
            now = time.monotonic()
            exp = self._seen.get(name)
            if exp is None or exp <= now:
                self._seen.pop(name, None)
                return None
            return "1"

    async def set(
        self, name: str, value: str, *, ex: int | None = None, nx: bool = False
    ) -> bool | None:
        async with self._lock:
            now = time.monotonic()
            expired = [k for k, exp_at in self._seen.items() if exp_at <= now]
            for k in expired:
                del self._seen[k]
            if nx and name in self._seen:
                return None
            ttl = ex if ex is not None else 900
            self._seen[name] = now + max(1, ttl)
            return True


class ReplayProtector:
    """Enforces single-use consumption of cryptographic nonces via Redis SET NX EX."""

    def __init__(self, redis_client: RedisNonceClient | None = None) -> None:
        self._redis = redis_client
        self._fallback = InMemoryNonceStore()

    def set_redis(self, redis_client: RedisNonceClient | None) -> None:
        self._redis = redis_client

    async def ensure_not_replayed(self, *, nonce: str, timeout_seconds: float = 0.15) -> None:
        """Fast pre-check before OTP validation so replayed tokens always trigger 409."""
        key = f"nonce:{nonce}"
        if self._redis is not None:
            try:
                existing = await asyncio.wait_for(self._redis.get(key), timeout=timeout_seconds)
                if existing is not None:
                    raise AppError(
                        409,
                        "TOKEN_REPLAY_ATTEMPT",
                        "Resolution token nonce has already been consumed",
                    )
                return
            except AppError:
                raise
            except Exception:
                pass
        if await self._fallback.get(key) is not None:
            raise AppError(
                409,
                "TOKEN_REPLAY_ATTEMPT",
                "Resolution token nonce has already been consumed",
            )

    async def consume_nonce(
        self,
        *,
        nonce: str,
        ttl_seconds: int,
        timeout_seconds: float = 0.15,
    ) -> str:
        """Consume `nonce` atomically (`SET nonce:<id> 1 NX EX <ttl>`).

        Returns the backend ('redis'/'memory') or raises AppError(409, TOKEN_REPLAY_ATTEMPT).
        """
        key = f"nonce:{nonce}"
        ttl = max(1, ttl_seconds)

        if self._redis is not None:
            try:
                acquired = await asyncio.wait_for(
                    self._redis.set(key, "1", nx=True, ex=ttl),
                    timeout=timeout_seconds,
                )
                if not acquired:
                    raise AppError(
                        409,
                        "TOKEN_REPLAY_ATTEMPT",
                        "Resolution token nonce has already been consumed",
                    )
                return "redis"
            except AppError:
                raise
            except Exception:
                # If Redis is temporarily unreachable, fall back to in-process store + DB lock
                pass

        acquired_mem = await self._fallback.set(key, "1", nx=True, ex=ttl)
        if not acquired_mem:
            raise AppError(
                409,
                "TOKEN_REPLAY_ATTEMPT",
                "Resolution token nonce has already been consumed",
            )
        return "memory"
