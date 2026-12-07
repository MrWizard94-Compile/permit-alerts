"""Settings loaded from environment variables (and an optional .env file).

Secrets are NEVER hard-coded. See .env.example for every variable.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # optional: load a local .env file when python-dotenv is installed
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        raise SystemExit(f"Config error: {name} must be a number, got {raw!r}")


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise SystemExit(f"Config error: {name} must be a number, got {raw!r}")


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    # Storage
    db_path: Path = field(default_factory=lambda: Path(_env("PERMIT_DB_PATH", "state/seen_permits.db")))

    # Data sources
    socrata_app_token: str = field(default_factory=lambda: _env("SOCRATA_APP_TOKEN"))
    user_agent: str = field(
        default_factory=lambda: _env(
            "BOT_USER_AGENT",
            "WPAI-PermitAlerts/1.0 (commercial permit digest; contact: "
            + (_env("BOT_CONTACT_EMAIL") or "set BOT_CONTACT_EMAIL")
            + ")",
        )
    )
    http_timeout: int = field(default_factory=lambda: _env_int("HTTP_TIMEOUT", 90))
    http_attempts: int = field(default_factory=lambda: _env_int("HTTP_ATTEMPTS", 4))
    http_backoff: float = field(default_factory=lambda: _env_float("HTTP_BACKOFF_SECONDS", 10))
    lookback_days: int = field(default_factory=lambda: _env_int("LOOKBACK_DAYS", 7))
    default_min_valuation: int = field(default_factory=lambda: _env_int("DEFAULT_MIN_VALUATION", 100_000))
    max_rows_per_source: int = field(default_factory=lambda: _env_int("MAX_ROWS_PER_SOURCE", 20_000))

    # Delivery
    delivery_window_hours: int = field(default_factory=lambda: _env_int("DELIVERY_WINDOW_HOURS", 72))
    max_items_per_digest: int = field(default_factory=lambda: _env_int("MAX_ITEMS_PER_DIGEST", 30))
    send_empty_digest: bool = field(default_factory=lambda: _env_bool("SEND_EMPTY_DIGEST", True))
    from_email: str = field(default_factory=lambda: _env("DIGEST_FROM_EMAIL"))
    reply_to: str = field(default_factory=lambda: _env("DIGEST_REPLY_TO"))
    email_provider: str = field(default_factory=lambda: _env("EMAIL_PROVIDER", "auto").lower())
    resend_api_key: str = field(default_factory=lambda: _env("RESEND_API_KEY"))
    smtp_host: str = field(default_factory=lambda: _env("SMTP_HOST"))
    smtp_port: int = field(default_factory=lambda: _env_int("SMTP_PORT", 587))
    smtp_user: str = field(default_factory=lambda: _env("SMTP_USER"))
    smtp_pass: str = field(default_factory=lambda: _env("SMTP_PASS"))
    business_name: str = field(default_factory=lambda: _env("BUSINESS_NAME", "WPAI Permit Alerts"))
    business_address: str = field(default_factory=lambda: _env("BUSINESS_POSTAL_ADDRESS", "[Business mailing address]"))
    manage_url: str = field(default_factory=lambda: _env("MANAGE_SUBSCRIPTION_URL"))

    # LLM (optional)
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "auto").lower())
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL"))
    llm_base_url: str = field(default_factory=lambda: _env("LLM_BASE_URL"))
    llm_batch_size: int = field(default_factory=lambda: _env_int("LLM_BATCH_SIZE", 15))
    llm_price_in: float = field(default_factory=lambda: _env_float("LLM_PRICE_INPUT_PER_MTOK", -1))
    llm_price_out: float = field(default_factory=lambda: _env_float("LLM_PRICE_OUTPUT_PER_MTOK", -1))

    # Stripe
    stripe_secret_key: str = field(default_factory=lambda: _env("STRIPE_SECRET_KEY"))
    stripe_webhook_secret: str = field(default_factory=lambda: _env("STRIPE_WEBHOOK_SECRET"))
    price_per_client_month: float = field(default_factory=lambda: _env_float("PRICE_PER_CLIENT_MONTH", 79.0))
    fixed_costs_month: float = field(default_factory=lambda: _env_float("FIXED_COSTS_PER_MONTH", 0.0))


def load_settings() -> Settings:
    return Settings()
