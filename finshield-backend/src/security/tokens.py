"""Cryptographic nominee hold-resolution tokens (PASETO-style v4/HMAC-SHA256) with nonce & TTL."""

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from src.core.config import settings
from src.core.errors import AppError

_TOKEN_PREFIX = "v4.finshield"


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def hash_secret(value: str) -> str:
    """Return deterministic SHA-256 hex digest so raw tokens/OTPs are never persisted."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TokenClaims:
    """Verified claims extracted from a hold-resolution token."""

    evaluation_id: str
    nominee_id: str
    nonce: str
    issued_at: datetime
    expires_at: datetime


class TokenService:
    """Issues and verifies signed single-use hold-resolution tokens with strict TTL & nonce."""

    def __init__(
        self,
        secret: str | None = None,
        ttl_seconds: int | None = None,
    ) -> None:
        raw_secret = (secret or settings.token_secret).encode("utf-8")
        # Derive a fixed 32-byte signing key via SHA-256
        self._key = hashlib.sha256(raw_secret).digest()
        self._ttl_seconds = ttl_seconds or settings.token_ttl_seconds

    def issue_token(
        self,
        *,
        evaluation_id: str,
        nominee_id: str = "nominee_default",
        ttl_seconds: int | None = None,
    ) -> tuple[str, TokenClaims]:
        """Issue a signed token with unique cryptographic nonce and strict expiry."""
        now = datetime.now(UTC)
        exp = now + timedelta(seconds=ttl_seconds or self._ttl_seconds)
        nonce = secrets.token_urlsafe(18)
        payload = {
            "sub": evaluation_id,
            "nom": nominee_id,
            "jti": nonce,
            "iat": int(now.timestamp()),
            "exp": int(exp.timestamp()),
        }
        payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        payload_b64 = _b64u_encode(payload_bytes)
        signing_input = f"{_TOKEN_PREFIX}.{payload_b64}".encode("ascii")
        sig = hmac.new(self._key, signing_input, hashlib.sha256).digest()
        token = f"{_TOKEN_PREFIX}.{payload_b64}.{_b64u_encode(sig)}"
        claims = TokenClaims(
            evaluation_id=evaluation_id,
            nominee_id=nominee_id,
            nonce=nonce,
            issued_at=now,
            expires_at=exp,
        )
        return token, claims

    def verify_token(self, token: str, *, expected_evaluation_id: str) -> TokenClaims:
        """Verify token signature, structure, evaluation_id binding, and expiration."""
        parts = token.split(".")
        if len(parts) != 4 or f"{parts[0]}.{parts[1]}" != _TOKEN_PREFIX:
            raise AppError(401, "INVALID_TOKEN", "Malformed resolution token")

        payload_b64, sig_b64 = parts[2], parts[3]
        signing_input = f"{_TOKEN_PREFIX}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(self._key, signing_input, hashlib.sha256).digest()

        try:
            provided_sig = _b64u_decode(sig_b64)
            payload_raw = _b64u_decode(payload_b64)
            payload = json.loads(payload_raw.decode("utf-8"))
        except Exception as exc:
            raise AppError(401, "INVALID_TOKEN", "Corrupted resolution token") from exc

        if not hmac.compare_digest(provided_sig, expected_sig):
            raise AppError(401, "INVALID_TOKEN", "Invalid resolution token signature")

        if payload.get("sub") != expected_evaluation_id:
            raise AppError(401, "TOKEN_MISMATCH", "Token is not bound to this hold evaluation")

        nonce = payload.get("jti")
        exp_ts = payload.get("exp")
        iat_ts = payload.get("iat")
        nominee_id = payload.get("nom", "nominee_default")
        if not isinstance(nonce, str) or not nonce or not isinstance(exp_ts, int):
            raise AppError(401, "INVALID_TOKEN", "Incomplete token claims")

        now_ts = int(datetime.now(UTC).timestamp())
        if now_ts > exp_ts:
            raise AppError(410, "TOKEN_EXPIRED", "Resolution token has expired")

        return TokenClaims(
            evaluation_id=expected_evaluation_id,
            nominee_id=str(nominee_id),
            nonce=nonce,
            issued_at=datetime.fromtimestamp(int(iat_ts or now_ts), tz=UTC),
            expires_at=datetime.fromtimestamp(exp_ts, tz=UTC),
        )
