"""Persistent database models for multi-task session revocation and Google ID token replay protection."""

from datetime import datetime
from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utc_now


class RevokedSession(Base):
    """Stores revoked backend session JTIs so logout and account deletion work across all ECS tasks."""

    __tablename__ = "revoked_sessions"

    jti: Mapped[str] = mapped_column(String(128), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    revoked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class UsedGoogleToken(Base):
    """Tracks consumed Google ID token JTIs to prevent credential replay across ECS tasks."""

    __tablename__ = "used_google_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
