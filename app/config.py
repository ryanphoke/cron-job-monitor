"""Settings, read once from environment variables (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass(frozen=True)
class Settings:
    database_url: str
    base_url: str
    api_key: str
    status_page_password: str
    run_checker: bool
    check_interval_seconds: int
    ping_retention: int
    slack_webhook_url: str
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    smtp_starttls: bool
    email_from: str
    email_to: list[str]

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=_env("DATABASE_URL", "sqlite:///./monitor.db"),
            base_url=_env("BASE_URL", "http://localhost:8000").rstrip("/"),
            api_key=_env("API_KEY"),
            status_page_password=_env("STATUS_PAGE_PASSWORD"),
            run_checker=_env("RUN_CHECKER", "true").lower() in ("1", "true", "yes"),
            check_interval_seconds=int(_env("CHECK_INTERVAL_SECONDS", "60")),
            ping_retention=int(_env("PING_RETENTION", "100")),
            slack_webhook_url=_env("SLACK_WEBHOOK_URL"),
            smtp_host=_env("SMTP_HOST"),
            smtp_port=int(_env("SMTP_PORT", "587")),
            smtp_user=_env("SMTP_USER"),
            smtp_password=_env("SMTP_PASSWORD"),
            smtp_starttls=_env("SMTP_STARTTLS", "true").lower() in ("1", "true", "yes"),
            email_from=_env("ALERT_EMAIL_FROM"),
            email_to=[a.strip() for a in _env("ALERT_EMAIL_TO").split(",") if a.strip()],
        )


settings = Settings.from_env()
