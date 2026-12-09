"""6-digit OTP generation and verification bound to evaluation_id with attempt lockout."""

import asyncio
import hashlib
import hmac
import secrets
from typing import Any

from src.core.config import settings
from src.core.errors import AppError


def generate_otp() -> str:
    """Generate a cryptographically random 6-digit ASCII OTP."""
    return f"{secrets.randbelow(900000) + 100000:06d}"


def hash_otp(evaluation_id: str, otp: str, secret: str | None = None) -> str:
    """Bind OTP hash to both evaluation_id and server secret."""
    key = (secret or settings.token_secret).encode()
    msg = f"{evaluation_id}:{otp}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


class OtpValidator:
    """Validates 6-digit simulated OTPs with Redis/in-memory max-attempt lockout."""

    def __init__(
        self,
        *,
        redis_client: Any = None,
        max_attempts: int | None = None,
        ttl_seconds: int | None = None,
        secret: str | None = None,
    ) -> None:
        self._redis = redis_client
        self._max_attempts = max_attempts or settings.otp_max_attempts
        self._ttl_seconds = ttl_seconds or settings.otp_ttl_seconds
        self._secret = secret or settings.token_secret
        self._attempts: dict[str, int] = {}
        self._lock = asyncio.Lock()

    def set_redis(self, redis_client: Any) -> None:
        self._redis = redis_client

    async def _get_attempts(self, evaluation_id: str) -> int:
        key = f"otp_attempts:{evaluation_id}"
        if self._redis is not None:
            try:
                val = await asyncio.wait_for(self._redis.get(key), timeout=0.1)
                return int(val) if val is not None else 0
            except Exception:
                pass
        async with self._lock:
            return self._attempts.get(key, 0)

    async def _incr_attempts(self, evaluation_id: str) -> int:
        key = f"otp_attempts:{evaluation_id}"
        if self._redis is not None:
            try:
                count = await asyncio.wait_for(self._redis.incr(key), timeout=0.1)
                if int(count) == 1:
                    await asyncio.wait_for(
                        self._redis.expire(key, self._ttl_seconds), timeout=0.1
                    )
                return int(count)
            except Exception:
                pass
        async with self._lock:
            new_val = self._attempts.get(key, 0) + 1
            self._attempts[key] = new_val
            return new_val

    async def _clear_attempts(self, evaluation_id: str) -> None:
        key = f"otp_attempts:{evaluation_id}"
        if self._redis is not None:
            try:
                await asyncio.wait_for(self._redis.delete(key), timeout=0.1)
            except Exception:
                pass
        async with self._lock:
            self._attempts.pop(key, None)

    async def verify(
        self, *, evaluation_id: str, provided_otp: str, expected_otp_hash: str
    ) -> None:
        """Verify `provided_otp` against `expected_otp_hash` with lockout enforcement."""
        attempts = await self._get_attempts(evaluation_id)
        if attempts >= self._max_attempts:
            raise AppError(
                423,
                "OTP_LOCKED",
                "Maximum OTP verification attempts exceeded for this hold",
            )

        candidate_hash = hash_otp(evaluation_id, provided_otp, secret=self._secret)
        if not hmac.compare_digest(candidate_hash, expected_otp_hash):
            new_count = await self._incr_attempts(evaluation_id)
            if new_count >= self._max_attempts:
                raise AppError(
                    423,
                    "OTP_LOCKED",
                    "Maximum OTP verification attempts exceeded for this hold",
                )
            raise AppError(401, "INVALID_OTP", "Provided OTP does not match")

        await self._clear_attempts(evaluation_id)
