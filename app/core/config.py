"""Application configuration module using Pydantic Settings.

Reads configuration from environment variables and an optional .env file.
Secrets such as database passwords and AWS credentials are never hardcoded.
"""

from functools import lru_cache
import json
import os
import secrets
from typing import List, Optional, Union
from urllib.parse import quote_plus, urlsplit, urlunsplit

from pydantic import Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_WEAK_SECRET_SUBSTRINGS = (
    "replace_with",
    "changeme",
    "placeholder",
    "your_secret",
    "secret_key",
    "default_secret",
    "test_secret",
    "example",
)


def is_strong_session_secret(secret: str) -> bool:
    """Validate that a production SESSION_SECRET_KEY is sufficiently long, random, and non-placeholder."""
    clean = (secret or "").strip()
    if len(clean) < 32:
        return False
    lowered = clean.lower()
    if any(tok in lowered for tok in _WEAK_SECRET_SUBSTRINGS):
        return False
    if lowered in {"secret", "password", "admin", "development", "production"}:
        return False
    if len(set(clean)) < 10:
        return False
    return True


class Settings(BaseSettings):
    """Application settings with environment variable loading and validation."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    # Core Application Settings
    APP_NAME: str = "DaRI AI Picture Mirror API"
    APP_ENV: str = Field(default="development", description="Environment: development, test, staging, production")
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    LOG_LEVEL: str = "INFO"

    # Database Settings (PostgreSQL on AWS RDS)
    # If DATABASE_URL is directly provided (e.g. from AWS Secrets Manager), it takes precedence.
    DATABASE_URL: Optional[str] = None
    DB_HOST: str = "dariai-picture-mirror-dev.c7em0as8esn6.ap-south-2.rds.amazonaws.com"
    DB_PORT: int = 5432
    DB_NAME: str = "postgres"
    DB_USER: str = "postgres"
    DB_PASSWORD: str = ""
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800

    # AWS Settings
    AWS_REGION: str = "ap-south-2"
    S3_BUCKET_NAME: str = "dari-ai-picture-mirror-dev"

    # Security & CORS
    # Accepts comma-separated string (e.g. from env) or list of strings
    CORS_ORIGINS: Union[List[str], str] = []

    # Google OAuth 2.0 & Session Security
    GOOGLE_CLIENT_ID: str = ""
    AUTHORIZED_FOUNDER_EMAIL: str = "founder@dariai.tech"
    AUTHORIZED_FOUNDER_GOOGLE_SUB: str = ""
    AUTHORIZED_FOUNDER_PLAYER_ID: str = ""
    SESSION_SECRET_KEY: str = ""
    SESSION_TTL_SECONDS: int = 86400
    SESSION_COOKIE_NAME: str = "dariai_session"
    CSRF_COOKIE_NAME: str = "dariai_csrf"
    EMAIL_VERIFICATION_PROVIDER: str = ""
    _ephemeral_session_secret: str = PrivateAttr(default_factory=lambda: secrets.token_urlsafe(32))

    @field_validator("SESSION_SECRET_KEY", mode="before")
    @classmethod
    def extract_session_secret_from_json(cls, v: object) -> str:
        """Unwrap AWS Secrets Manager JSON payload if key-value secret is injected without :key::."""
        if v is None:
            return ""
        raw = str(v).strip()
        if raw.startswith("{") and raw.endswith("}"):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    for candidate in ("SESSION_SECRET_KEY", "session_secret_key", "secret", "value"):
                        if candidate in parsed and isinstance(parsed[candidate], str):
                            return parsed[candidate].strip()
            except Exception:
                pass
        return raw

    def get_google_client_id(self) -> str:
        """Return the trusted Google OAuth Client ID from settings or local config file.

        Database app_settings are intentionally never consulted so stale DB entries
        cannot override trusted configuration.
        """
        cid = (self.GOOGLE_CLIENT_ID or "").strip()
        if cid and "YOUR_GOOGLE_CLIENT_ID_HERE" not in cid and "your_google_client_id_here" not in cid:
            return cid

        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        config_file = os.path.join(base_dir, "google-auth-config.json")
        if os.path.exists(config_file):
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                    val = (cfg.get("client_id") or "").strip()
                    if val and "YOUR_GOOGLE_CLIENT_ID_HERE" not in val and "your_google_client_id_here" not in val:
                        return val
            except Exception:
                pass
        return ""

    def get_session_secret(self) -> str:
        """Return configured HMAC secret; fail closed in production, allow ephemeral only in dev/test."""
        configured = (self.SESSION_SECRET_KEY or "").strip()
        if (self.APP_ENV or "").strip().lower() == "production":
            if not is_strong_session_secret(configured):
                raise RuntimeError(
                    "SESSION_SECRET_KEY must be a strong secret (>=32 chars, high entropy) in production."
                )
            return configured
        if configured:
            return configured
        return self._ephemeral_session_secret

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        """Enforce mandatory SESSION_SECRET_KEY, non-wildcard CORS, and founder identity pinning in production."""
        if (self.APP_ENV or "").strip().lower() == "production":
            if not is_strong_session_secret(self.SESSION_SECRET_KEY):
                raise ValueError(
                    "Invalid or missing SESSION_SECRET_KEY for production: "
                    "must be at least 32 characters, non-placeholder, and have >= 10 distinct characters."
                )
            if any(origin == "*" for origin in (self.CORS_ORIGINS or [])):
                raise ValueError("Wildcard CORS_ORIGINS ('*') is not permitted in production.")
            founder_email = (self.AUTHORIZED_FOUNDER_EMAIL or "").strip().lower()
            if not founder_email or "@" not in founder_email:
                raise ValueError("AUTHORIZED_FOUNDER_EMAIL must be configured to a valid email in production.")
            founder_sub = (self.AUTHORIZED_FOUNDER_GOOGLE_SUB or "").strip()
            if not (founder_sub.isdigit() and len(founder_sub) >= 10):
                raise ValueError(
                    "AUTHORIZED_FOUNDER_GOOGLE_SUB must be configured to the verified numeric Google subject ID in production."
                )
            founder_pid = (self.AUTHORIZED_FOUNDER_PLAYER_ID or "").strip()
            if not founder_pid or any(tok in founder_pid.lower() for tok in _WEAK_SECRET_SUBSTRINGS):
                raise ValueError("AUTHORIZED_FOUNDER_PLAYER_ID must be configured in production (e.g. P1835).")
        return self

    @field_validator("CORS_ORIGINS", mode="after")
    @classmethod
    def assemble_cors_origins(cls, v: Union[List[str], str]) -> List[str]:
        if isinstance(v, str):
            if not v.strip():
                return []
            return [i.strip() for i in v.split(",") if i.strip()]
        if isinstance(v, list):
            return [str(item).strip() for item in v if str(item).strip()]
        return []

    @property
    def sqlalchemy_database_uri(self) -> str:
        """Construct or normalize the SQLAlchemy connection URI."""
        if self.DATABASE_URL:
            raw_url = self.DATABASE_URL.strip()
            # Standardize postgres:// to postgresql+psycopg2:// for SQLAlchemy 2.x
            if raw_url.startswith("postgres://"):
                return raw_url.replace("postgres://", "postgresql+psycopg2://", 1)
            if raw_url.startswith("postgresql://") and not raw_url.startswith("postgresql+"):
                return raw_url.replace("postgresql://", "postgresql+psycopg2://", 1)
            return raw_url

        # Build URI from individual components, safely encoding special characters
        encoded_user = quote_plus(self.DB_USER)
        encoded_password = quote_plus(self.DB_PASSWORD) if self.DB_PASSWORD else ""

        if encoded_password:
            user_pass = f"{encoded_user}:{encoded_password}"
        else:
            user_pass = encoded_user

        return f"postgresql+psycopg2://{user_pass}@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"

    def get_safe_database_uri_for_logging(self) -> str:
        """Return the database connection string with password redacted for safe logging."""
        try:
            full_uri = self.sqlalchemy_database_uri
            split = urlsplit(full_uri)
            if split.password:
                safe_netloc = split.netloc.replace(f":{split.password}@", ":***@")
                return urlunsplit((split.scheme, safe_netloc, split.path, split.query, split.fragment))
            return full_uri
        except Exception:
            return "postgresql+psycopg2://***:***@<redacted>"


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings singleton."""
    return Settings()
