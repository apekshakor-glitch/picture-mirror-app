"""FastAPI Router for Arcade Tournaments.

Stores and manages tournament brackets, match refereeing, and multiplayer event synchronization.
Matches the contract expected by www/app.js.
"""

import json
import logging
import random
import time
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.security import (
    require_admin_mutating_player,
    require_authenticated_mutating_player,
    require_authenticated_player,
)
from app.db.session import get_db
from app.models.app_setting import AppSetting
from app.models.player import Player
from app.services.tournament_stats import (
    record_player_tournament_event,
    round_name_for_bracket,
    stage_rank_for_round_name,
)

logger = logging.getLogger("dariai_picture_mirror.tournaments")

router = APIRouter(prefix="/api/tournaments", tags=["Tournaments"])


# --- Schemas ---

class TournamentCreateRequest(BaseModel):
    name: Optional[str] = "Tournament"
    game: Optional[str] = "prompt-mirror"
    organizerId: Optional[str] = None
    adminPlayerId: Optional[str] = None
    levels: Optional[List[int]] = [1, 2, 3]
    players: Optional[Any] = []
    bracket: Optional[List[List[Dict[str, Any]]]] = []


class TournamentJoinRequest(BaseModel):
    playerId: str


class SubroundStartRequest(BaseModel):
    playerId: str
    index: int
    level: int = 1
    isTiebreaker: bool = False
    hiddenPrompt: Optional[str] = ""
    originalImage: Optional[Any] = None


class SubroundPromptRequest(BaseModel):
    playerId: str
    prompt: str


class SubroundResultRequest(BaseModel):
    playerId: str
    image: Optional[Any] = None
    score: int
    feedback: Optional[str] = ""


# --- Storage Helpers ---

def _get_tournaments_dict(db: Session) -> Dict[str, Any]:
    setting = db.get(AppSetting, "arcade_tournaments")
    if setting and setting.value:
        try:
            return json.loads(setting.value)
        except Exception:
            return {}
    return {}


def _save_tournaments_dict(db: Session, data: Dict[str, Any]) -> None:
    setting = db.get(AppSetting, "arcade_tournaments")
    raw_json = json.dumps(data)
    if not setting:
        setting = AppSetting(
            key="arcade_tournaments",
            value=raw_json,
            is_secret=False,
        )
        db.add(setting)
    else:
        setting.value = raw_json
    db.commit()


# --- Bracket & Match Progression Logic ---

def advance_winner(tournament: dict, match: dict) -> None:
    """Advances match winner to the next round of the tournament bracket."""
    bracket = tournament.get("bracket", [])
    next_round_idx = match["roundIndex"] + 1

    # Check if final round was won
    if next_round_idx >= len(bracket):
        tournament["status"] = "completed"
        tournament["champion"] = match.get("winner")
        return

    next_match_idx = match["matchIndex"] // 2
    if next_match_idx < len(bracket[next_round_idx]):
        next_match = bracket[next_round_idx][next_match_idx]
        if match["matchIndex"] % 2 == 0:
            next_match["playerA"] = match.get("winner")
        else:
            next_match["playerB"] = match.get("winner")

        if next_match.get("playerA") and next_match.get("playerB"):
            next_match["status"] = "ready"


def _find_match(tournament: dict, match_id: str) -> Optional[dict]:
    """Finds a match within the tournament bracket given an ID formatted as 'roundIndex:matchIndex'."""
    try:
        parts = match_id.strip().split(":")
        if len(parts) != 2:
            return None
        r_idx, m_idx = int(parts[0]), int(parts[1])
        bracket = tournament.get("bracket", [])
        if 0 <= r_idx < len(bracket) and 0 <= m_idx < len(bracket[r_idx]):
            return bracket[r_idx][m_idx]
    except Exception:
        return None
    return None


# --- Endpoints ---

@router.get("")
def list_tournaments(
    game: Optional[str] = None,
    db: Session = Depends(get_db),
    _current_player: Player = Depends(require_authenticated_player),
):
    """List tournaments, optionally filtered by game (e.g. prompt-mirror)."""
    t_dict = _get_tournaments_dict(db)
    tournaments = list(t_dict.values())
    if game:
        tournaments = [t for t in tournaments if t.get("game") == game]
    # Sort descending by creation time
    tournaments.sort(key=lambda t: t.get("createdAt", 0), reverse=True)
    return {"tournaments": tournaments}


@router.post("/create")
def create_tournament(
    payload: TournamentCreateRequest,
    db: Session = Depends(get_db),
    current_admin: Player = Depends(require_admin_mutating_player),
):
    """Create a new tournament bracket. Restricted to authenticated admin players."""
    if not current_admin or current_admin.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Only admin users can create tournaments.",
        )
    admin_id = current_admin.id

    t_dict = _get_tournaments_dict(db)
    tid = f"T{random.randint(1000, 9999)}"
    while tid in t_dict:
        tid = f"T{random.randint(1000, 9999)}"

    # Build standardized bracket structure
    bracket_in = payload.bracket or []
    bracket = []
    for round_idx, round_matches in enumerate(bracket_in):
        current_round = []
        for match_idx, m_in in enumerate(round_matches):
            pA = m_in.get("playerA")
            pB = m_in.get("playerB")
            m_status = m_in.get("status")
            if not m_status:
                m_status = "ready" if pA and pB else ("bye" if pA and not pB and round_idx == 0 else "pending")

            winner_id = m_in.get("winnerId")
            winner = None
            if winner_id:
                if pA and pA.get("id") == winner_id:
                    winner = pA
                elif pB and pB.get("id") == winner_id:
                    winner = pB

            match_obj = {
                "id": f"{round_idx}:{match_idx}",
                "roundIndex": round_idx,
                "matchIndex": match_idx,
                "playerA": pA,
                "playerB": pB,
                "status": m_status,
                "winner": winner,
                "winnerId": winner_id,
                "totals": {},
                "subRounds": [],
                "needsTiebreaker": False,
            }
            current_round.append(match_obj)
        bracket.append(current_round)

    tournament = {
        "id": tid,
        "name": (payload.name or "Tournament").strip(),
        "game": payload.game or "prompt-mirror",
        "organizerId": admin_id,
        "createdAt": time.time(),
        "status": "ready",
        "bracket": bracket,
        "players": payload.players or [],
        "levels": payload.levels or [1, 2, 3],
    }

    # Automatically resolve round 0 byes
    if bracket and len(bracket) > 0:
        for m in bracket[0]:
            if m.get("status") == "bye":
                m["status"] = "done"
                m["winner"] = m.get("playerA")
                m["winnerId"] = m["playerA"].get("id") if m.get("playerA") else None
                advance_winner(tournament, m)

    t_dict[tid] = tournament
    _save_tournaments_dict(db, t_dict)
    logger.info("Created tournament %s (%s) with %d rounds", tid, tournament["name"], len(bracket))

    return {"ok": True, "tournament": tournament}


@router.get("/{tournament_id}")
def get_tournament(
    tournament_id: str,
    db: Session = Depends(get_db),
    _current_player: Player = Depends(require_authenticated_player),
):
    """Get tournament details by ID."""
    t_dict = _get_tournaments_dict(db)
    tournament = t_dict.get(tournament_id.strip().upper())
    if not tournament:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")
    return {"ok": True, "tournament": tournament}


@router.post("/{tournament_id}/join")
def join_tournament(
    tournament_id: str,
    payload: TournamentJoinRequest,
    db: Session = Depends(get_db),
    current_player: Player = Depends(require_authenticated_mutating_player),
):
    """Determines a player's current status and active match within a tournament."""
    if current_player.id != payload.playerId.strip() and current_player.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Cannot join a tournament as another player.",
        )
    t_dict = _get_tournaments_dict(db)
    tid = tournament_id.strip().upper()
    tournament = t_dict.get(tid)
    if not tournament:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")

    player_id = payload.playerId.strip()
    bracket = tournament.get("bracket", [])
    t_name = tournament.get("name", "Tournament")

    # 1. Check if tournament is completed and player is champion
    if tournament.get("status") == "completed" or (bracket and bracket[-1] and bracket[-1][0].get("winnerId")):
        final_match = bracket[-1][0]
        if final_match.get("winnerId") == player_id:
            return {"ok": True, "state": "champion", "tournamentName": t_name}

    # 2. Check if player was registered in tournament
    player_found = False
    for p in tournament.get("players", []):
        p_id = p.get("id") if isinstance(p, dict) else str(p)
        if p_id == player_id:
            player_found = True
            break
    if not player_found:
        for round_matches in bracket:
            for m in round_matches:
                pA = m.get("playerA")
                pB = m.get("playerB")
                if (pA and pA.get("id") == player_id) or (pB and pB.get("id") == player_id):
                    player_found = True
                    break
            if player_found:
                break

    if not player_found:
        return {"ok": False, "error": "Player is not registered in this tournament."}

    # 3. Check if player has already been eliminated in an earlier completed match
    for round_matches in bracket:
        for m in round_matches:
            if m.get("status") == "done":
                pA = m.get("playerA")
                pB = m.get("playerB")
                is_pA = pA and pA.get("id") == player_id
                is_pB = pB and pB.get("id") == player_id
                if (is_pA or is_pB) and m.get("winnerId") != player_id:
                    return {"ok": True, "state": "eliminated", "tournamentName": t_name}

    # 4. Check if player has won the final match
    if bracket and bracket[-1] and bracket[-1][0].get("winnerId") == player_id:
        return {"ok": True, "state": "champion", "tournamentName": t_name}

    # 5. Look for active or ready match for this player
    for round_idx, round_matches in enumerate(bracket):
        for match_idx, m in enumerate(round_matches):
            pA = m.get("playerA")
            pB = m.get("playerB")
            is_pA = pA and pA.get("id") == player_id
            is_pB = pB and pB.get("id") == player_id
            if is_pA or is_pB:
                if m.get("status") in ("ready", "active"):
                    role = "a" if is_pA else "b"
                    m["status"] = "active"
                    _save_tournaments_dict(db, t_dict)
                    return {
                        "ok": True,
                        "state": "playing",
                        "matchId": m.get("id", f"{round_idx}:{match_idx}"),
                        "role": role,
                        "tournamentName": t_name,
                        "levels": tournament.get("levels", [1, 2, 3]),
                        "match": m,
                    }
                elif m.get("status") in ("pending", "bye") or not pA or not pB:
                    return {"ok": True, "state": "waiting", "tournamentName": t_name}

    return {"ok": True, "state": "waiting", "tournamentName": t_name}


@router.get("/{tournament_id}/matches/{match_id}")
def get_match(
    tournament_id: str,
    match_id: str,
    db: Session = Depends(get_db),
    _current_player: Player = Depends(require_authenticated_player),
):
    """Fetch live match state for polling during gameplay."""
    t_dict = _get_tournaments_dict(db)
    tid = tournament_id.strip().upper()
    tournament = t_dict.get(tid)
    if not tournament:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")

    m = _find_match(tournament, match_id)
    if not m:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Match not found.")

    return {
        "ok": True,
        "levels": tournament.get("levels", [1, 2, 3]),
        "match": m,
    }


@router.post("/{tournament_id}/matches/{match_id}/subround/start")
def start_subround(
    tournament_id: str,
    match_id: str,
    payload: SubroundStartRequest,
    db: Session = Depends(get_db),
    current_player: Player = Depends(require_authenticated_mutating_player),
):
    """Initializes a sub-round with target image and prompt. Concurrency-safe against dual client requests."""
    if current_player.id != payload.playerId.strip() and current_player.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Cannot start a match sub-round as another player.",
        )
    t_dict = _get_tournaments_dict(db)
    tid = tournament_id.strip().upper()
    tournament = t_dict.get(tid)
    if not tournament:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")

    m = _find_match(tournament, match_id)
    if not m:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Match not found.")

    subs = m.setdefault("subRounds", [])
    # If subround was already started by the other player, return existing
    for s in subs:
        if s.get("index") == payload.index:
            return {"ok": True, "subRound": s}

    new_sub = {
        "index": payload.index,
        "level": payload.level,
        "isTiebreaker": payload.isTiebreaker,
        "hiddenPrompt": payload.hiddenPrompt or "",
        "originalImage": payload.originalImage,
        "status": "active",
        "a": {"prompt": None, "image": None, "score": None, "feedback": None},
        "b": {"prompt": None, "image": None, "score": None, "feedback": None},
        "winnerId": None,
    }
    subs.append(new_sub)
    m["status"] = "active"
    _save_tournaments_dict(db, t_dict)

    return {"ok": True, "subRound": new_sub}


@router.post("/{tournament_id}/matches/{match_id}/subround/{subround_index}/prompt")
def submit_subround_prompt(
    tournament_id: str,
    match_id: str,
    subround_index: int,
    payload: SubroundPromptRequest,
    db: Session = Depends(get_db),
    current_player: Player = Depends(require_authenticated_mutating_player),
):
    """Records a player's guess prompt during a match sub-round."""
    if current_player.id != payload.playerId.strip() and current_player.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Cannot submit a prompt as another player.",
        )
    t_dict = _get_tournaments_dict(db)
    tid = tournament_id.strip().upper()
    tournament = t_dict.get(tid)
    if not tournament:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")

    m = _find_match(tournament, match_id)
    if not m:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Match not found.")

    pA_id = m.get("playerA", {}).get("id") if m.get("playerA") else None
    pB_id = m.get("playerB", {}).get("id") if m.get("playerB") else None
    pid = payload.playerId.strip()

    if pid == pA_id:
        role = "a"
    elif pid == pB_id:
        role = "b"
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Player not in this match.")

    subs = m.get("subRounds", [])
    target_sub = None
    for s in subs:
        if s.get("index") == subround_index:
            target_sub = s
            break
    if not target_sub:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subround not found.")

    target_sub[role]["prompt"] = payload.prompt.strip()
    _save_tournaments_dict(db, t_dict)

    return {"ok": True}


@router.post("/{tournament_id}/matches/{match_id}/subround/{subround_index}/result")
def submit_subround_result(
    tournament_id: str,
    match_id: str,
    subround_index: int,
    payload: SubroundResultRequest,
    db: Session = Depends(get_db),
    current_player: Player = Depends(require_authenticated_mutating_player),
):
    """Submits player score & recreation image. Calculates round and match winners once both players finish."""
    if current_player.id != payload.playerId.strip() and current_player.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Cannot submit match results as another player.",
        )
    t_dict = _get_tournaments_dict(db)
    tid = tournament_id.strip().upper()
    tournament = t_dict.get(tid)
    if not tournament:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")

    m = _find_match(tournament, match_id)
    if not m:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Match not found.")

    pA = m.get("playerA")
    pB = m.get("playerB")
    pA_id = pA.get("id") if pA else None
    pB_id = pB.get("id") if pB else None
    pid = payload.playerId.strip()

    if pid == pA_id:
        role = "a"
    elif pid == pB_id:
        role = "b"
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Player not in this match.")

    subs = m.get("subRounds", [])
    target_sub = None
    for s in subs:
        if s.get("index") == subround_index:
            target_sub = s
            break
    if not target_sub:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subround not found.")

    score_val = max(0, min(100, int(payload.score or 0)))
    target_sub[role]["image"] = payload.image
    target_sub[role]["score"] = score_val
    target_sub[role]["feedback"] = payload.feedback or ""

    # Evaluate whether both players completed this sub-round
    entry_a = target_sub.get("a", {})
    entry_b = target_sub.get("b", {})
    if entry_a.get("score") is not None and entry_b.get("score") is not None:
        target_sub["status"] = "done"
        sc_a = entry_a["score"]
        sc_b = entry_b["score"]
        if sc_a > sc_b:
            target_sub["winnerId"] = pA_id
        elif sc_b > sc_a:
            target_sub["winnerId"] = pB_id
        else:
            target_sub["winnerId"] = None

        game_name = tournament.get("game") or "prompt-mirror"
        sub_lvl = target_sub.get("level", 1)

        # Record subround difficulty level stats for both players if not yet recorded
        if not target_sub.get("stats_recorded"):
            record_player_tournament_event(
                db=db,
                player_id=pA_id,
                game=game_name,
                event_type="tournament-level",
                level=sub_lvl,
                score=sc_a,
            )
            record_player_tournament_event(
                db=db,
                player_id=pB_id,
                game=game_name,
                event_type="tournament-level",
                level=sub_lvl,
                score=sc_b,
            )
            target_sub["stats_recorded"] = True

        # Recompute match totals across all completed sub-rounds
        totals = {pA_id: 0, pB_id: 0}
        for s in subs:
            if s.get("status") == "done":
                totals[pA_id] += s.get("a", {}).get("score") or 0
                totals[pB_id] += s.get("b", {}).get("score") or 0
        m["totals"] = totals

        # Check whether match criteria has been met
        levels = tournament.get("levels") or [1, 2, 3]
        done_subs = [s for s in subs if s.get("status") == "done"]
        tot_a = totals[pA_id]
        tot_b = totals[pB_id]

        if len(done_subs) >= len(levels):
            if tot_a > tot_b:
                m["status"] = "done"
                m["winner"] = pA
                m["winnerId"] = pA_id
                m["needsTiebreaker"] = False
                advance_winner(tournament, m)
            elif tot_b > tot_a:
                m["status"] = "done"
                m["winner"] = pB
                m["winnerId"] = pB_id
                m["needsTiebreaker"] = False
                advance_winner(tournament, m)
            else:
                m["needsTiebreaker"] = True

            # If match concluded, record match results for both players
            if m["status"] == "done" and not m.get("stats_recorded"):
                bracket = tournament.get("bracket", [])
                stage_label = round_name_for_bracket(bracket, m.get("roundIndex", 0))
                stage_rank = stage_rank_for_round_name(stage_label)
                record_player_tournament_event(
                    db=db,
                    player_id=pA_id,
                    game=game_name,
                    event_type="match",
                    won=(m["winnerId"] == pA_id),
                    stage_label=stage_label,
                    stage_rank=stage_rank,
                    score=tot_a,
                )
                record_player_tournament_event(
                    db=db,
                    player_id=pB_id,
                    game=game_name,
                    event_type="match",
                    won=(m["winnerId"] == pB_id),
                    stage_label=stage_label,
                    stage_rank=stage_rank,
                    score=tot_b,
                )
                m["stats_recorded"] = True

                # If entire tournament is won, record champion win
                if tournament.get("status") == "completed" and not tournament.get("stats_recorded"):
                    champ = tournament.get("champion")
                    champ_id = champ.get("id") if isinstance(champ, dict) else champ
                    if champ_id:
                        record_player_tournament_event(
                            db=db,
                            player_id=champ_id,
                            game=game_name,
                            event_type="tournament-won",
                        )
                    tournament["stats_recorded"] = True

    _save_tournaments_dict(db, t_dict)
    return {"ok": True, "match": m}
