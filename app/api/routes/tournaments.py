"""FastAPI Router for Arcade Tournaments.

Stores and manages tournament brackets, match refereeing, and multiplayer event synchronization.
Matches the contract expected by www/app.js.
"""

import copy
import json
import logging
import random
import time
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.security import (
    is_verified_founder_admin,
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
    theme: Optional[str] = "cyberpunk"
    players: Optional[Any] = []
    bracket: Optional[List[List[Dict[str, Any]]]] = []


class TournamentJoinRequest(BaseModel):
    playerId: str
    playerName: Optional[str] = None


class TournamentLeaveRequest(BaseModel):
    playerId: str


class TournamentStartRequest(BaseModel):
    adminPlayerId: Optional[str] = None
    organizerId: Optional[str] = None


class TournamentDeleteRequest(BaseModel):
    adminPlayerId: Optional[str] = None
    organizerId: Optional[str] = None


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
        winner = match.get("winner")
        tournament["champion"] = winner
        if isinstance(winner, dict):
            tournament["championId"] = winner.get("id")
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


def _enrich_tournament_summary(t: dict) -> dict:
    """Adds computed display metadata expected by frontend tournament lists & brackets."""
    bracket = t.get("bracket") or []
    ready_count = 0
    active_round_idx = max(0, len(bracket) - 1) if bracket else 0
    found_active = False

    for r_idx, rnd in enumerate(bracket):
        for m in rnd:
            st = m.get("status")
            if st in ("ready", "active"):
                ready_count += 1
                if not found_active:
                    active_round_idx = r_idx
                    found_active = True
            elif st == "pending" and not found_active:
                active_round_idx = r_idx
                found_active = True

    champ = t.get("champion")
    champ_name = champ.get("name") if isinstance(champ, dict) else t.get("championName")
    champ_id = champ.get("id") if isinstance(champ, dict) else t.get("championId")

    levels_list = t.get("levels") or [1]
    enriched = dict(t)
    enriched["bracket"] = [
        [_redact_active_match_prompts(m) for m in rnd]
        for rnd in bracket
    ]
    enriched["playerCount"] = len(t.get("players") or [])
    enriched["readyCount"] = ready_count
    enriched["difficultyLevel"] = levels_list[0] if levels_list else 1
    enriched["roundsPerMatch"] = len(levels_list)
    enriched["theme"] = t.get("theme", "cyberpunk")
    if t.get("status") == "lobby":
        enriched["roundLabel"] = "Lobby — open to join"
    else:
        enriched["roundLabel"] = round_name_for_bracket(bracket, active_round_idx) if bracket else "Match"
    enriched["championId"] = champ_id
    enriched["championName"] = champ_name
    return enriched


def _build_knockout_bracket(players: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Builds a randomized single-elimination knockout bracket with round-0 byes."""
    deduped = []
    seen_ids = set()
    for p in players:
        if isinstance(p, dict):
            pid = str(p.get("id") or "").strip()
            pname = str(p.get("name") or pid).strip()
        else:
            pid = str(p).strip()
            pname = pid
        if pid and pid.lower() not in seen_ids:
            seen_ids.add(pid.lower())
            deduped.append({"id": pid, "name": pname})

    random.shuffle(deduped)
    n = len(deduped)
    size = 1
    while size < n:
        size *= 2
    byes = size - n

    bye_players = deduped[:byes]
    match_players = deduped[byes:]
    slot_descriptors = [(p, None) for p in bye_players]
    for i in range(0, len(match_players), 2):
        slot_descriptors.append((match_players[i], match_players[i + 1]))
    random.shuffle(slot_descriptors)

    round0 = []
    for m_idx, (pA, pB) in enumerate(slot_descriptors):
        m_status = "ready" if (pA and pB) else ("bye" if (pA and not pB) else "pending")
        round0.append(
            {
                "id": f"0:{m_idx}",
                "roundIndex": 0,
                "matchIndex": m_idx,
                "playerA": pA,
                "playerB": pB,
                "status": m_status,
                "winner": None,
                "winnerId": None,
                "totals": {},
                "subRounds": [],
                "needsTiebreaker": False,
            }
        )

    bracket = [round0]
    prev_count = len(round0)
    r_idx = 1
    while prev_count > 1:
        count = prev_count // 2
        current_round = []
        for m_idx in range(count):
            current_round.append(
                {
                    "id": f"{r_idx}:{m_idx}",
                    "roundIndex": r_idx,
                    "matchIndex": m_idx,
                    "playerA": None,
                    "playerB": None,
                    "status": "pending",
                    "winner": None,
                    "winnerId": None,
                    "totals": {},
                    "subRounds": [],
                    "needsTiebreaker": False,
                }
            )
        bracket.append(current_round)
        prev_count = count
        r_idx += 1

    return bracket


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
    return {"tournaments": [_enrich_tournament_summary(t) for t in tournaments]}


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

    is_lobby = len(bracket) == 0
    tournament = {
        "id": tid,
        "name": (payload.name or "Tournament").strip(),
        "game": payload.game or "prompt-mirror",
        "organizerId": admin_id,
        "createdAt": time.time(),
        "status": "lobby" if is_lobby else "ready",
        "bracket": bracket,
        "players": payload.players or [],
        "levels": payload.levels or [1, 2, 3],
        "theme": (payload.theme or "cyberpunk").strip(),
    }

    # Automatically resolve round 0 byes when created with a pre-built bracket
    if bracket and len(bracket) > 0:
        for m in bracket[0]:
            if m.get("status") == "bye":
                m["status"] = "done"
                m["winner"] = m.get("playerA")
                m["winnerId"] = m["playerA"].get("id") if m.get("playerA") else None
                advance_winner(tournament, m)

    t_dict[tid] = tournament
    _save_tournaments_dict(db, t_dict)
    logger.info("Created tournament %s (%s) status=%s with %d rounds", tid, tournament["name"], tournament["status"], len(bracket))

    return {"ok": True, "tournament": _enrich_tournament_summary(tournament)}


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
    return {"ok": True, "tournament": _enrich_tournament_summary(tournament)}


@router.post("/{tournament_id}/join")
def join_tournament(
    tournament_id: str,
    payload: TournamentJoinRequest,
    db: Session = Depends(get_db),
    current_player: Player = Depends(require_authenticated_mutating_player),
):
    """Determines a player's current status and active match within a tournament."""
    if current_player.id != payload.playerId.strip() and not is_verified_founder_admin(current_player):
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

    # 0. If tournament is in open lobby state, register the signed-in player automatically
    if tournament.get("status") == "lobby":
        players_list = tournament.setdefault("players", [])
        already_joined = any(
            (p.get("id") if isinstance(p, dict) else str(p)).strip().lower() == player_id.lower()
            for p in players_list
        )
        if not already_joined:
            db_player = db.get(Player, player_id)
            resolved_id = db_player.id if db_player else player_id
            resolved_name = (
                db_player.name
                if db_player
                else ((payload.playerName or "").strip() or player_id)
            )
            players_list.append({"id": resolved_id, "name": resolved_name})
            _save_tournaments_dict(db, t_dict)
            logger.info("Player %s (%s) joined lobby %s", resolved_name, resolved_id, tid)

        return {
            "ok": True,
            "state": "lobby",
            "tournamentName": t_name,
            "tournament": _enrich_tournament_summary(tournament),
        }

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
        return {
            "ok": False,
            "error": "This tournament has already started and you were not registered in the lobby.",
        }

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
                        "theme": tournament.get("theme", "cyberpunk"),
                        "match": m,
                    }
                elif m.get("status") in ("pending", "bye") or not pA or not pB:
                    return {"ok": True, "state": "waiting", "tournamentName": t_name}

    return {"ok": True, "state": "waiting", "tournamentName": t_name}


@router.post("/{tournament_id}/leave")
def leave_tournament_lobby(
    tournament_id: str,
    payload: TournamentLeaveRequest,
    db: Session = Depends(get_db),
    current_player: Player = Depends(require_authenticated_mutating_player),
):
    """Allows a signed-in player (or admin) to leave a tournament while it is still in the lobby phase."""
    if current_player.id != payload.playerId.strip() and not is_verified_founder_admin(current_player):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Cannot leave a tournament lobby as another player.",
        )
    t_dict = _get_tournaments_dict(db)
    tid = tournament_id.strip().upper()
    tournament = t_dict.get(tid)
    if not tournament:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")

    if tournament.get("status") != "lobby":
        return {"ok": False, "error": "Cannot leave after the tournament has started."}

    pid = payload.playerId.strip().lower()
    tournament["players"] = [
        p
        for p in tournament.get("players", [])
        if (p.get("id") if isinstance(p, dict) else str(p)).strip().lower() != pid
    ]
    _save_tournaments_dict(db, t_dict)
    return {"ok": True, "tournament": _enrich_tournament_summary(tournament)}


@router.post("/{tournament_id}/start")
def start_tournament_lobby(
    tournament_id: str,
    payload: TournamentStartRequest,
    db: Session = Depends(get_db),
    current_admin: Player = Depends(require_admin_mutating_player),
):
    """Host/Admin starts a lobby tournament, generating the knockout bracket from joined players."""
    if not current_admin or current_admin.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Only admin users can start tournaments.",
        )

    t_dict = _get_tournaments_dict(db)
    tid = tournament_id.strip().upper()
    tournament = t_dict.get(tid)
    if not tournament:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")

    if tournament.get("status") != "lobby":
        return {"ok": True, "tournament": _enrich_tournament_summary(tournament)}

    players = tournament.get("players") or []
    if len(players) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least 2 players must join the lobby before starting the tournament.",
        )

    bracket = _build_knockout_bracket(players)
    tournament["bracket"] = bracket
    tournament["status"] = "ready"

    # Auto-resolve round 0 byes
    if bracket and len(bracket) > 0:
        for m in bracket[0]:
            if m.get("status") == "bye":
                m["status"] = "done"
                m["winner"] = m.get("playerA")
                m["winnerId"] = m["playerA"].get("id") if m.get("playerA") else None
                advance_winner(tournament, m)

    # Record tournament-start events for all joined players
    game_name = tournament.get("game") or "prompt-mirror"
    for p in players:
        pid = p.get("id") if isinstance(p, dict) else str(p)
        if pid:
            record_player_tournament_event(
                db=db,
                player_id=pid,
                game=game_name,
                event_type="tournament-start",
            )

    _save_tournaments_dict(db, t_dict)
    logger.info("Started tournament %s with %d players and %d rounds", tid, len(players), len(bracket))
    return {"ok": True, "tournament": _enrich_tournament_summary(tournament)}


@router.post("/{tournament_id}/delete")
def delete_tournament(
    tournament_id: str,
    payload: TournamentDeleteRequest,
    db: Session = Depends(get_db),
    current_admin: Player = Depends(require_admin_mutating_player),
):
    """Deletes a tournament. Strictly restricted to authenticated admin users."""
    if not current_admin or current_admin.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Only admin users can delete tournaments.",
        )

    t_dict = _get_tournaments_dict(db)
    tid = tournament_id.strip().upper()
    if tid not in t_dict:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found.")

    del t_dict[tid]
    _save_tournaments_dict(db, t_dict)
    logger.info("Admin %s deleted tournament %s", current_admin.id, tid)
    return {"ok": True, "deletedId": tid}


def _redact_active_match_prompts(match: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of a match with hiddenPrompt cleared on active subrounds."""
    redacted = copy.deepcopy(match)
    for sub in redacted.get("subRounds", []) or []:
        if sub.get("status") != "done":
            sub["hiddenPrompt"] = ""
    return redacted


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
        "theme": tournament.get("theme", "cyberpunk"),
        "match": _redact_active_match_prompts(m),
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
    if current_player.id != payload.playerId.strip() and not is_verified_founder_admin(current_player):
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
    if current_player.id != payload.playerId.strip() and not is_verified_founder_admin(current_player):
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
    if current_player.id != payload.playerId.strip() and not is_verified_founder_admin(current_player):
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
