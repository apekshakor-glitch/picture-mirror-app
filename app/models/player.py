"""Player model representing authenticated players and admin role management."""

import random
from datetime import datetime
from typing import TYPE_CHECKING, List, Optional
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base, TimestampMixin, utc_now

if TYPE_CHECKING:
    from app.models.round import Round
    from app.models.game_stat import PlayerGameStat
    from app.models.app_setting import AppSetting


def generate_player_id() -> str:
    """Generates a player ID matching the frontend format: 'P' + 4 random digits (e.g. 'P4821')."""
    return f"P{random.randint(1000, 9999)}"


class Player(Base, TimestampMixin):
    """
    Represents a player authenticated via Google Email Authentication.
    Supports role-based access ('admin' vs 'participant') and admin OpenAI API key storage.
    """
    __tablename__ = "players"

    id: Mapped[str] = mapped_column(
        String(64),
        primary_key=True,
        default=generate_player_id,
    )
    email: Mapped[str] = mapped_column(
        String(255),
        unique=True,
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(
        String(32),
        default="participant",
        nullable=False,
    )
    google_id: Mapped[Optional[str]] = mapped_column(
        String(128),
        unique=True,
        nullable=True,
        index=True,
    )
    avatar_url: Mapped[Optional[str]] = mapped_column(
        String(512),
        nullable=True,
    )
    auth_provider: Mapped[str] = mapped_column(
        String(32),
        default="google",
        nullable=False,
    )
    openai_api_key: Mapped[Optional[str]] = mapped_column(
        String(512),
        nullable=True,
    )
    device_token: Mapped[Optional[str]] = mapped_column(
        String(128),
        nullable=True,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        nullable=False,
    )
    last_active_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
        index=True,
    )

    # Relationships
    rounds: Mapped[List["Round"]] = relationship(
        "Round",
        back_populates="player",
        cascade="all, delete-orphan",
    )
    game_stats: Mapped[List["PlayerGameStat"]] = relationship(
        "PlayerGameStat",
        back_populates="player",
        cascade="all, delete-orphan",
    )
    settings_updated: Mapped[List["AppSetting"]] = relationship(
        "AppSetting",
        back_populates="updated_by_player",
    )

    __table_args__ = (
        CheckConstraint(
            "role IN ('admin', 'participant')",
            name="chk_players_role",
        ),
        CheckConstraint(
            "auth_provider IN ('google', 'email')",
            name="chk_players_auth_provider",
        ),
    )

    def to_dict(self, all_tournament_stats: Optional[dict] = None) -> dict:
        """Returns player dictionary matching frontend expected JSON schema."""
        games_dict = {}
        # Safely inspect loaded attributes to avoid unintended lazy database queries
        stats = self.__dict__.get("game_stats")
        if stats:
            for stat in stats:
                g = stat.game or "prompt-mirror"
                if g not in games_dict:
                    games_dict[g] = {
                        "solo": {
                            "played": 0,
                            "roundsPlayed": 0,
                            "bestScore": 0,
                            "totalScore": 0,
                            "byLevel": {},
                            "highScores": {},
                        },
                        "tournament": {
                            "tournamentsPlayed": 0,
                            "tournamentsWon": 0,
                            "matchesPlayed": 0,
                            "matchesWon": 0,
                            "bestRoundLabel": "",
                            "totalMatchScore": 0,
                            "byLevel": {},
                        },
                    }
                lvl_key = str(stat.level)
                rounds = int(stat.rounds_played or 0)
                best = int(stat.high_score or 0)
                solo = games_dict[g]["solo"]
                solo["played"] += rounds
                solo["roundsPlayed"] = max(solo["roundsPlayed"], rounds)
                solo["bestScore"] = max(solo["bestScore"], best)
                solo["totalScore"] += best * rounds
                solo["highScores"][lvl_key] = best
                solo["byLevel"][lvl_key] = {
                    "played": rounds,
                    "bestScore": best,
                    "totalScore": best * rounds,
                }

        # Merge tournament stats from persistence layer if provided
        player_tstats = {}
        if all_tournament_stats:
            if self.id in all_tournament_stats:
                player_tstats = all_tournament_stats[self.id]
            else:
                for k, v in all_tournament_stats.items():
                    if k.lower() == self.id.lower():
                        player_tstats = v
                        break
                if not player_tstats and any(
                    k in ("prompt-mirror", "emoji-charades", "code-mirror")
                    for k in all_tournament_stats.keys()
                ):
                    player_tstats = all_tournament_stats

        if player_tstats:
            for g, t_data in player_tstats.items():
                if g not in games_dict:
                    games_dict[g] = {
                        "solo": {
                            "played": 0,
                            "roundsPlayed": 0,
                            "bestScore": 0,
                            "totalScore": 0,
                            "byLevel": {},
                            "highScores": {},
                        },
                        "tournament": {
                            "tournamentsPlayed": 0,
                            "tournamentsWon": 0,
                            "matchesPlayed": 0,
                            "matchesWon": 0,
                            "bestRoundLabel": "",
                            "totalMatchScore": 0,
                            "byLevel": {},
                        },
                    }
                games_dict[g]["tournament"] = {
                    "tournamentsPlayed": int(t_data.get("tournamentsPlayed", 0)),
                    "tournamentsWon": int(t_data.get("tournamentsWon", 0)),
                    "matchesPlayed": int(t_data.get("matchesPlayed", 0)),
                    "matchesWon": int(t_data.get("matchesWon", 0)),
                    "bestRoundLabel": str(t_data.get("bestRoundLabel", "") or ""),
                    "totalMatchScore": int(t_data.get("totalMatchScore", 0)),
                    "byLevel": t_data.get("byLevel", {}) or {},
                }

        return {
            "id": self.id,
            "name": self.name,
            "email": self.email,
            "role": self.role,
            "googleId": self.google_id,
            "avatar": self.avatar_url,
            "authProvider": self.auth_provider,
            "hasApiKey": bool(self.openai_api_key),
            "createdAt": self.created_at.timestamp() if self.created_at else None,
            "games": games_dict,
        }

    def __repr__(self) -> str:
        return f"<Player id='{self.id}' email='{self.email}' role='{self.role}'>"

