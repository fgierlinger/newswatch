"""Application settings, loaded from environment variables (and Docker secrets)."""

from __future__ import annotations

import os
import re
from datetime import timedelta
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

SECRETS_DIR = "/run/secrets"


def parse_duration(value: str | int | float | timedelta) -> timedelta:
    """Parse '30m', '6h', '1d', '90s' or a plain number of seconds."""
    if isinstance(value, timedelta):
        return value
    if isinstance(value, (int, float)):
        return timedelta(seconds=value)
    text = str(value).strip()
    if text.isdigit():
        return timedelta(seconds=int(text))
    match = _DURATION_RE.match(text)
    if not match:
        raise ValueError(f"invalid duration {value!r}; use e.g. '30m', '6h', '1d'")
    amount, unit = match.groups()
    return timedelta(seconds=int(amount) * _UNIT_SECONDS[unit.lower()])


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Docker/Podman secrets: a file /run/secrets/smtp_password overrides SMTP_PASSWORD.
        secrets_dir=SECRETS_DIR if os.path.isdir(SECRETS_DIR) else None,
    )

    # --- What to watch -----------------------------------------------------
    watch_url: str = "https://turnsport-kaernten.at/startseite-kft/kaernten-news/"
    check_interval: timedelta = timedelta(days=1)
    # Links whose path matches this regex count as articles. The default fits
    # WordPress date permalinks (/2026/11/17/slug/). If nothing matches, the
    # watcher falls back to comparing a hash of the page's text.
    item_link_pattern: str = r"/\d{4}/\d{2}/\d{2}/[^/]+/?$"
    # Optional CSS selector to restrict which part of the page is watched.
    content_selector: str | None = None
    site_name: str = "Turnsport Kärnten – Kärnten News"
    request_timeout: float = 20.0
    user_agent: str = "newswatch/1.0 (+change notifications for subscribers)"

    # --- Web app -----------------------------------------------------------
    public_base_url: str = "http://localhost:8000"
    secret_key: str = Field(min_length=32)
    database_path: str = "/data/newswatch.db"
    confirm_token_max_age: timedelta = timedelta(days=2)
    check_email_deliverability: bool = True
    rate_limit_per_hour: int = 5

    # --- SMTP --------------------------------------------------------------
    smtp_host: str = "localhost"
    smtp_port: int = 587
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_timeout: float = 30.0
    mail_from: str = "newswatch@example.com"
    mail_from_name: str = "Newswatch"

    log_level: str = "INFO"

    @field_validator("check_interval", "confirm_token_max_age", mode="before")
    @classmethod
    def _parse_duration(cls, value):
        return parse_duration(value)

    @field_validator("check_interval")
    @classmethod
    def _min_interval(cls, value: timedelta) -> timedelta:
        if value < timedelta(minutes=5):
            raise ValueError("CHECK_INTERVAL must be at least 5m to be polite to the site")
        return value

    @field_validator("item_link_pattern")
    @classmethod
    def _valid_regex(cls, value: str) -> str:
        re.compile(value)
        return value

    @field_validator("secret_key")
    @classmethod
    def _real_secret(cls, value: str) -> str:
        if value.startswith("change-me"):
            raise ValueError("set SECRET_KEY to a random value, see .env.example")
        return value

    @field_validator("public_base_url")
    @classmethod
    def _strip_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("content_selector", "smtp_username", "smtp_password", mode="before")
    @classmethod
    def _empty_to_none(cls, value):
        return value or None


@lru_cache
def get_settings() -> Settings:
    return Settings()
