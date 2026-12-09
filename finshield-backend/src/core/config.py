from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FINSHIELD_", env_file=".env", extra="ignore")

    app_name: str = "FinShield API"
    app_version: str = "0.2.0"
    policy_version: str = "v2.0-fastpath"

    # PostgreSQL 16 (asyncpg) or SQLite (aiosqlite) fallback for local dev/tests
    database_url: str = "sqlite+aiosqlite:///./finshield_local.db"
    # Redis 7 URL
    redis_url: str = "redis://localhost:6379/0"

    # Security & Token settings
    token_secret: str = "finshield-dev-ephemeral-secret-change-in-prod-32bytes"
    token_ttl_seconds: int = 900  # 15 minutes
    otp_max_attempts: int = 3
    otp_ttl_seconds: int = 900

    # Fast-path & Fail-open budgets
    fast_path_budget_ms: int = 200  # internal budget to stay strictly <300ms total
    redis_timeout_ms: int = 75
    db_timeout_ms: int = 180
    idempotency_ttl_seconds: int = 86400
    require_redis: bool = False

    # Deterministic risk thresholds
    allow_threshold: float = 0.30
    hold_threshold: float = 0.70
    block_threshold: float = 0.92
    high_value_paise_threshold: int = 2_000_000  # INR 20,000

    # CORS origins for local Vite dev
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:3000"]

    # Auto-create tables on startup (convenient for local/Docker without separate migration step)
    auto_create_tables: bool = True


settings = Settings()
