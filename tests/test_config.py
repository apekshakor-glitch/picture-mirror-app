"""Tests for configuration validation, URL encoding, and credential masking."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_settings_default_values() -> None:
    """Test standard settings defaults."""
    settings = Settings(
        DB_HOST="test-host.rds.amazonaws.com",
        DB_USER="postgres",
        DB_PASSWORD="plainpassword",
        DB_NAME="testdb",
        DB_PORT=5432,
    )
    assert settings.DB_PORT == 5432
    assert "postgresql+psycopg2://" in settings.sqlalchemy_database_uri
    assert "plainpassword" in settings.sqlalchemy_database_uri


def test_special_characters_in_password_url_encoding() -> None:
    """Test that special characters in passwords (e.g. @, :, #, %, /) are safely encoded."""
    complex_password = "p@ss:w/ord#1%extra"
    settings = Settings(
        DB_HOST="test-host.rds.amazonaws.com",
        DB_USER="postgres",
        DB_PASSWORD=complex_password,
        DB_NAME="testdb",
    )
    uri = settings.sqlalchemy_database_uri
    # Must not contain unencoded @ or : in the password segment that breaks URL parsing
    assert complex_password not in uri
    assert "p%40ss%3Aw%2Ford%231%25extra" in uri


def test_safe_database_uri_masks_password() -> None:
    """Test that get_safe_database_uri_for_logging redacts the password."""
    settings = Settings(
        DB_HOST="dariai-picture-mirror-dev.c7em0as8esn6.ap-south-2.rds.amazonaws.com",
        DB_USER="postgres",
        DB_PASSWORD="super_secret_rds_password_12345",
        DB_NAME="postgres",
    )
    safe_uri = settings.get_safe_database_uri_for_logging()
    assert "super_secret_rds_password_12345" not in safe_uri
    assert ":***@" in safe_uri
    assert "dariai-picture-mirror-dev.c7em0as8esn6.ap-south-2.rds.amazonaws.com" in safe_uri


def test_cors_origins_parsing() -> None:
    """Test parsing of CORS_ORIGINS from comma-separated string."""
    settings = Settings(
        CORS_ORIGINS="https://app.dari.ai, https://mirror.dari.ai",
        DB_HOST="localhost",
    )
    assert settings.CORS_ORIGINS == ["https://app.dari.ai", "https://mirror.dari.ai"]


def test_direct_database_url_normalization() -> None:
    """Test that postgres:// is normalized to postgresql+psycopg2://."""
    settings = Settings(
        DATABASE_URL="postgres://user:pass@host:5432/dbname",
    )
    assert settings.sqlalchemy_database_uri.startswith("postgresql+psycopg2://")


def test_invalid_configuration_port_type() -> None:
    """Test that invalid configuration types raise Pydantic ValidationError."""
    with pytest.raises(ValidationError):
        Settings(DB_PORT="not_a_valid_port_number")  # type: ignore


def test_production_requires_strong_session_secret_and_no_wildcard_cors() -> None:
    """Production environment must reject empty, short, placeholder, or low-entropy session secrets and * CORS."""
    for bad_secret in [
        "",
        "short",
        "replace_with_a_long_random_secret_string",
        "changeme_1234567890_abcdef_placeholder",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    ]:
        with pytest.raises(ValidationError):
            Settings(APP_ENV="production", SESSION_SECRET_KEY=bad_secret, CORS_ORIGINS="https://dariai.in")

    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            SESSION_SECRET_KEY="X8$kL9#pQ2mV7!nR4vW6yZ1cB5tH0jD3",
            CORS_ORIGINS="*",
        )

    ok_settings = Settings(
        APP_ENV="production",
        SESSION_SECRET_KEY="X8$kL9#pQ2mV7!nR4vW6yZ1cB5tH0jD3",
        CORS_ORIGINS="https://dariai.in",
        AUTHORIZED_FOUNDER_EMAIL="founder@dariai.tech",
        AUTHORIZED_FOUNDER_GOOGLE_SUB="100710738268802576074",
        AUTHORIZED_FOUNDER_PLAYER_ID="P1835",
    )
    assert ok_settings.get_session_secret() == "X8$kL9#pQ2mV7!nR4vW6yZ1cB5tH0jD3"
    assert ok_settings.CORS_ORIGINS == ["https://dariai.in"]
    assert ok_settings.AUTHORIZED_FOUNDER_GOOGLE_SUB == "100710738268802576074"
    assert ok_settings.AUTHORIZED_FOUNDER_PLAYER_ID == "P1835"

    # Production must reject missing/placeholder/legacy AUTHORIZED_FOUNDER_GOOGLE_SUB or AUTHORIZED_FOUNDER_PLAYER_ID
    for bad_sub in ["", "google-123456", "replace_with_sub", "12345"]:
        with pytest.raises(ValidationError):
            Settings(
                APP_ENV="production",
                SESSION_SECRET_KEY="X8$kL9#pQ2mV7!nR4vW6yZ1cB5tH0jD3",
                CORS_ORIGINS="https://dariai.in",
                AUTHORIZED_FOUNDER_GOOGLE_SUB=bad_sub,
                AUTHORIZED_FOUNDER_PLAYER_ID="P1835",
            )

    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            SESSION_SECRET_KEY="X8$kL9#pQ2mV7!nR4vW6yZ1cB5tH0jD3",
            CORS_ORIGINS="https://dariai.in",
            AUTHORIZED_FOUNDER_GOOGLE_SUB="100710738268802576074",
            AUTHORIZED_FOUNDER_PLAYER_ID="",
        )

    # AWS Secrets Manager JSON wrapper containing SESSION_SECRET_KEY is safely unwrapped
    json_wrapped = Settings(
        APP_ENV="production",
        SESSION_SECRET_KEY='{"SESSION_SECRET_KEY": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"}',
        CORS_ORIGINS="https://dariai.in,https://gaming.dariai.in",
        AUTHORIZED_FOUNDER_EMAIL="founder@dariai.tech",
        AUTHORIZED_FOUNDER_GOOGLE_SUB="100710738268802576074",
        AUTHORIZED_FOUNDER_PLAYER_ID="P1835",
    )
    assert json_wrapped.get_session_secret() == "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

    with pytest.raises(ValidationError):
        Settings(
            APP_ENV="production",
            SESSION_SECRET_KEY='{"SESSION_SECRET_KEY": "too_short"}',
            CORS_ORIGINS="https://dariai.in",
            AUTHORIZED_FOUNDER_GOOGLE_SUB="100710738268802576074",
            AUTHORIZED_FOUNDER_PLAYER_ID="P1835",
        )
