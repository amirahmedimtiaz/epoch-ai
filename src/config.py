from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Optional

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional dependency in minimal envs
    load_dotenv = None


DEFAULT_ATOM_FEED_URL = "https://epoch.ai/atom.xml"
DEFAULT_SUBSTACK_FEED_URL = "https://epochai.substack.com/feed"


def _env_str(name: str, default: str = "") -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    cleaned = raw.strip()
    return cleaned if cleaned else default


def _env_optional_str(name: str) -> Optional[str]:
    raw = os.getenv(name)
    if raw is None:
        return None
    cleaned = raw.strip()
    return cleaned or None


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return int(raw)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _parse_receivers(raw: str) -> list[str]:
    return [addr.strip() for addr in raw.split(",") if addr.strip()]


@dataclass
class Settings:
    atom_feed_url: str = DEFAULT_ATOM_FEED_URL
    substack_feed_url: str = DEFAULT_SUBSTACK_FEED_URL
    include_substack_brief: bool = False
    alert_on_updates: bool = False
    max_item_age_days: int = 14
    max_items_per_run: int = 10
    request_timeout_seconds: int = 25
    email_sender: str = ""
    email_password: str = ""
    email_receivers: list[str] = field(default_factory=list)
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    openai_api_key: str = ""
    openai_base_url: Optional[str] = None
    openai_model: str = "gpt-5-nano"
    openai_reasoning_effort: str = "low"
    openai_max_input_chars: int = 16000
    openai_max_output_tokens: int = 1500
    state_branch: str = "alert-state"
    state_file: str = "state.json"
    alerts_paused: bool = False
    health_alert_threshold: int = 3
    health_alert_cooldown_hours: int = 6
    dry_run: bool = False
    display_timezone: str = "Asia/Tokyo"

    def validate_email_config(self) -> None:
        """Raise ValueError if required SMTP credentials/recipients are missing."""
        missing: list[str] = []
        if not self.email_sender:
            missing.append("EMAIL_SENDER")
        if not self.email_password:
            missing.append("EMAIL_PASSWORD")
        if not self.email_receivers:
            missing.append("EMAIL_RECEIVER")
        if missing:
            raise ValueError(f"Missing required email configuration: {', '.join(missing)}")


def load_settings(
    *,
    env_file: str | Path | None = None,
    load_env: bool = True,
    dry_run: Optional[bool] = None,
    require_email: bool = False,
) -> Settings:
    """Load Settings from environment variables (and optional .env file)."""
    if load_env and load_dotenv is not None:
        if env_file is not None:
            load_dotenv(env_file, override=False)
        else:
            load_dotenv(override=False)

    resolved_dry_run = _env_bool("DRY_RUN", False) if dry_run is None else bool(dry_run)
    raw_receivers = os.getenv("EMAIL_RECEIVER", "")
    if not raw_receivers.strip():
        raw_receivers = os.getenv("EMAIL_RECEIVERS", "")

    settings = Settings(
        atom_feed_url=_env_str("ATOM_FEED_URL", DEFAULT_ATOM_FEED_URL),
        substack_feed_url=_env_str("SUBSTACK_FEED_URL", DEFAULT_SUBSTACK_FEED_URL),
        include_substack_brief=_env_bool("INCLUDE_SUBSTACK_BRIEF", False),
        alert_on_updates=_env_bool("ALERT_ON_UPDATES", False),
        max_item_age_days=_env_int("MAX_ITEM_AGE_DAYS", 14),
        max_items_per_run=_env_int("MAX_ITEMS_PER_RUN", 10),
        request_timeout_seconds=_env_int("REQUEST_TIMEOUT_SECONDS", 25),
        email_sender=_env_str("EMAIL_SENDER", ""),
        email_password=_env_str("EMAIL_PASSWORD", ""),
        email_receivers=_parse_receivers(raw_receivers),
        smtp_host=_env_str("SMTP_HOST", "smtp.gmail.com"),
        smtp_port=_env_int("SMTP_PORT", 465),
        openai_api_key=_env_str("OPENAI_API_KEY", ""),
        openai_base_url=_env_optional_str("OPENAI_BASE_URL"),
        openai_model=_env_str("OPENAI_MODEL", "gpt-5-nano"),
        openai_reasoning_effort=_env_str("OPENAI_REASONING_EFFORT", "low"),
        openai_max_input_chars=_env_int("OPENAI_MAX_INPUT_CHARS", 16000),
        openai_max_output_tokens=_env_int("OPENAI_MAX_OUTPUT_TOKENS", 1500),
        state_branch=_env_str("STATE_BRANCH", "alert-state"),
        state_file=_env_str("STATE_FILE", "state.json"),
        alerts_paused=_env_bool("ALERTS_PAUSED", False),
        health_alert_threshold=_env_int("HEALTH_ALERT_THRESHOLD", 3),
        health_alert_cooldown_hours=_env_int("HEALTH_ALERT_COOLDOWN_HOURS", 6),
        dry_run=resolved_dry_run,
        display_timezone=_env_str("DISPLAY_TIMEZONE", "Asia/Tokyo"),
    )

    if require_email and not settings.dry_run:
        settings.validate_email_config()

    return settings
