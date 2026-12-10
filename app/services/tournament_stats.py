"""Tournament Statistics persistence service.

Persists player tournament performance metrics across games:
- tournamentsPlayed: count of tournaments entered
- tournamentsWon: count of tournaments won as champion
- matchesPlayed: count of tournament matches played
- matchesWon: count of tournament matches won
- bestRoundLabel: furthest round reached (e.g. "Final", "Semifinal", "Champion")
- bestStageRank: numerical rank corresponding to bestRoundLabel (higher is better)
- totalMatchScore: cumulative total match score
- byLevel: per-difficulty level statistics (played, totalScore, bestScore)

Stored in PostgreSQL via AppSetting(key="arcade_tournament_stats") as a JSON mapping:
{
    "<player_id>": {
        "<game>": {
            "tournamentsPlayed": int,
            "tournamentsWon": int,
            "matchesPlayed": int,
            "matchesWon": int,
            "bestRoundLabel": str,
            "bestStageRank": int,
            "totalMatchScore": int,
            "byLevel": {
                "1": {"played": int, "totalScore": int, "bestScore": int},
                "2": {"played": int, "totalScore": int, "bestScore": int},
                "3": {"played": int, "totalScore": int, "bestScore": int}
            }
        }
    }
}
"""

import json
import logging
from typing import Any, Dict, Optional
from sqlalchemy.orm import Session
from app.models.app_setting import AppSetting

logger = logging.getLogger("dariai_picture_mirror.tournament_stats")

SETTING_KEY = "arcade_tournament_stats"


def default_tournament_stats() -> Dict[str, Any]:
    """Returns a blank tournament stat dictionary structure for a player."""
    return {
        "tournamentsPlayed": 0,
        "tournamentsWon": 0,
        "matchesPlayed": 0,
        "matchesWon": 0,
        "bestRoundLabel": "",
        "bestStageRank": 0,
        "totalMatchScore": 0,
        "byLevel": {},
    }


def stage_rank_for_round_name(label: str) -> int:
    """Returns numerical rank for a tournament round name so higher round finishes supersede lower ones."""
    lbl = (label or "").strip().lower()
    if "champion" in lbl or "winner" in lbl:
        return 5
    if "final" in lbl and "semifinal" not in lbl and "quarterfinal" not in lbl:
        return 4
    if "semifinal" in lbl:
        return 3
    if "quarterfinal" in lbl:
        return 2
    return 1


def round_name_for_bracket(bracket: list, round_index: int) -> str:
    """Determines canonical round label ('Final', 'Semifinal', 'Quarterfinal', 'Round of N') given the tournament bracket."""
    if not bracket or round_index < 0 or round_index >= len(bracket):
        return "Match"
    matches_in_round = len(bracket[round_index])
    if matches_in_round == 1:
        return "Final"
    if matches_in_round == 2:
        return "Semifinal"
    if matches_in_round == 4:
        return "Quarterfinal"
    return f"Round of {matches_in_round * 2}"


def _get_tournament_stats_dict(db: Session) -> Dict[str, Any]:
    """Retrieves the full tournament stats JSON dictionary from the database."""
    try:
        setting = db.get(AppSetting, SETTING_KEY)
        if setting and setting.value:
            return json.loads(setting.value)
    except Exception as e:
        logger.warning(f"Error reading tournament stats from database: {e}")
    return {}


def _save_tournament_stats_dict(db: Session, data: Dict[str, Any]) -> None:
    """Persists the tournament stats dictionary to PostgreSQL via AppSetting."""
    raw_json = json.dumps(data)
    setting = db.get(AppSetting, SETTING_KEY)
    if not setting:
        setting = AppSetting(
            key=SETTING_KEY,
            value=raw_json,
            is_secret=False,
        )
        db.add(setting)
    else:
        setting.value = raw_json
    db.commit()


def get_all_tournament_stats(db: Session) -> Dict[str, Any]:
    """Returns all player tournament stats from the database."""
    return _get_tournament_stats_dict(db)


def get_player_tournament_stats(
    db: Session, player_id: str, game: Optional[str] = None
) -> Dict[str, Any]:
    """Fetches tournament stats for a specific player ID, optionally filtered by game."""
    all_stats = _get_tournament_stats_dict(db)
    p_stats = all_stats.get(player_id.strip(), {})
    if game:
        return p_stats.get(game, default_tournament_stats())
    return p_stats


def record_player_tournament_event(
    db: Session,
    player_id: str,
    game: str,
    event_type: str,
    won: Optional[bool] = None,
    stage_label: Optional[str] = None,
    stage_rank: Optional[int] = None,
    score: Optional[int] = None,
    level: Optional[int] = None,
) -> None:
    """Updates tournament statistics for a player given an event."""
    pid = (player_id or "").strip()
    if not pid:
        return

    game_name = (game or "prompt-mirror").strip()
    all_stats = _get_tournament_stats_dict(db)
    if pid not in all_stats:
        all_stats[pid] = {}
    if game_name not in all_stats[pid]:
        all_stats[pid][game_name] = default_tournament_stats()

    t = all_stats[pid][game_name]

    if event_type == "tournament-start":
        t["tournamentsPlayed"] = int(t.get("tournamentsPlayed", 0)) + 1

    elif event_type == "match":
        t["matchesPlayed"] = int(t.get("matchesPlayed", 0)) + 1
        if won:
            t["matchesWon"] = int(t.get("matchesWon", 0)) + 1
        if score is not None:
            t["totalMatchScore"] = int(t.get("totalMatchScore", 0)) + max(0, int(score))

        cur_rank = int(t.get("bestStageRank", 0))
        new_rank = (
            stage_rank
            if stage_rank is not None
            else stage_rank_for_round_name(stage_label or "")
        )
        if new_rank > cur_rank:
            t["bestStageRank"] = new_rank
            t["bestRoundLabel"] = stage_label or ""
        elif not t.get("bestRoundLabel") and stage_label:
            t["bestRoundLabel"] = stage_label
            t["bestStageRank"] = new_rank

    elif event_type == "tournament-level":
        lvl_key = str(level if level is not None else 1)
        if "byLevel" not in t or not isinstance(t["byLevel"], dict):
            t["byLevel"] = {}
        if lvl_key not in t["byLevel"]:
            t["byLevel"][lvl_key] = {"played": 0, "totalScore": 0, "bestScore": 0}

        sc = max(0, min(100, int(score or 0)))
        lvl_stat = t["byLevel"][lvl_key]
        lvl_stat["played"] = int(lvl_stat.get("played", 0)) + 1
        lvl_stat["totalScore"] = int(lvl_stat.get("totalScore", 0)) + sc
        lvl_stat["bestScore"] = max(int(lvl_stat.get("bestScore", 0)), sc)

    elif event_type == "tournament-won":
        t["tournamentsWon"] = int(t.get("tournamentsWon", 0)) + 1
        t["bestRoundLabel"] = "Champion"
        t["bestStageRank"] = max(int(t.get("bestStageRank", 0)), 5)

    _save_tournament_stats_dict(db, all_stats)


def delete_player_tournament_stats(db: Session, player_id: str) -> None:
    """Removes a player's tournament statistics when their profile is deleted."""
    pid = (player_id or "").strip()
    if not pid:
        return
    all_stats = _get_tournament_stats_dict(db)
    if pid in all_stats:
        del all_stats[pid]
        _save_tournament_stats_dict(db, all_stats)

